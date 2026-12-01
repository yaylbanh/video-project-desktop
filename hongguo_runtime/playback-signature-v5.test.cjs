'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const crypto=require('node:crypto');
const {gzipSync}=require('node:zlib');
const signer=require('./playback-signature-v5');
const rows=name=>JSON.parse(fs.readFileSync(path.join(__dirname,name),'utf8'));
test('32 independent upstream SDK digest vectors cover every timestamp rotation',()=>{
  const vectors=rows('signing-v5-f13.json');
  assert.equal(vectors.length,32);
  for(const row of vectors){
    const digest=signer.hashF13V5(Buffer.from(row.query,'hex'),Buffer.from(row.body,'hex'),row.ts);
    assert.equal(digest.subarray(0,16).toString('hex'),row.digest,`timestamp ${row.ts}`);
    assert.equal(digest.length,20);
    assert.equal(digest[16]&0x24,0x24);
  }
});
test('four independent upstream carrier vectors match byte for byte',()=>{
  const vectors=rows('signing-v5-carrier.json');assert.equal(vectors.length,4);
  for(const row of vectors){
    const actual=signer.encryptCarrierV5(Buffer.from(row.source,'hex'),Buffer.from(row.key,'hex'),Buffer.from(row.iv,'hex'),row.ts);
    assert.equal(actual.toString('hex'),row.encrypted,`carrier ${row.ts&3}`);
  }
});
const values={aid:'8662',app_name:'novelread',version_code:'74332',version_name:'7.4.3.32',channel:'vivo_8662_64',
  device_platform:'android',device_type:'PGT-AN10',os_version:'12',update_version_code:'74332',
  iid:'456',cdid:'synthetic',device_id:'123',_rticket:'1800000000000'};
const options={random:()=>0.5,processNonce:'synthetic',processStarted:1800000000000};
const body=gzipSync(Buffer.from('{"mixed_video_id_map":{"1004":["123"]}}'));
test('32 signed envelopes bind exact body, final ticket, identity and v5 header/version',()=>{
  for(let ts=1800000000;ts<1800000032;ts++){
    const req=signer.signPlaybackV5('https://example.test/model',values,body,ts*1000,options);
    const url=new URL(req.url), ticket=Number(url.searchParams.get('_rticket'));
    assert.ok(ticket>=ts*1000&&ticket<=ts*1000+1023);
    assert.equal(url.searchParams.has('ts'),false);
    for(const [key,value] of Object.entries(values))if(key!=='_rticket')assert.equal(url.searchParams.get(key),value);
    assert.equal(signer.branchV5(url.search.slice(1),body,ts),0);
    assert.equal(req.headers['x-khronos'],String(ts));
    assert.equal(req.headers['x-ss-stub'],crypto.createHash('md5').update(body).digest('hex').toUpperCase());
    assert.strictEqual(req.body,body);
    assert.equal(req.headers['x-medusa'],signer.medusaV5(req.url,body,ts,values,options));
    assert.notEqual(req.headers['x-medusa'],signer.medusaV5(req.url,body,ts,{...values,device_id:'789'},options));
    assert.deepEqual(Object.keys(req.headers).sort(),['Content-Type','x-helios','x-khronos','x-medusa','x-ss-stub'].sort());
    const envelope=Buffer.from(req.headers['x-medusa'],'base64');
    assert.equal((envelope.readUInt32LE(0)^ts)>>>0,5);
    const prefix=Buffer.from(envelope.subarray(4,20));
    for(let i=0;i<prefix.length;i++)prefix[i]^=(ts>>>((i&3)*8))&255;
    assert.equal(prefix.toString('hex'),'2d4b4fca49750d433fb5ae2c226dcc56');
    assert.ok(envelope.length>248);
  }
});
test('query encoding matches Kotlin URLEncoder and does not mutate caller objects',()=>{
  assert.equal(signer.encodeQuery({text:"a b!~*'()"}),'text=a%20b%21~*%27%28%29');
  const original={...values};signer.signPlaybackV5('https://example.test/model',values,body,1800000000000,options);
  assert.deepEqual(values,original);
});
test('malformed inputs and unsupported digest branches fail before signing',()=>{
  assert.throws(()=>signer.signPlaybackV5('http://example.test/model',values,body),{code:'INVALID_REQUEST'});
  assert.throws(()=>signer.signPlaybackV5('https://example.test/model',{...values,device_id:''},body),{code:'INVALID_REQUEST'});
  assert.throws(()=>signer.signPlaybackV5('https://example.test/model',values,'not bytes'),{code:'INVALID_REQUEST'});
  assert.throws(()=>signer.hashF13V5(Buffer.alloc(1),Buffer.alloc(16),0),{code:'INVALID_REQUEST'});
  assert.throws(()=>signer.encryptCarrierV5(Buffer.alloc(247),Buffer.alloc(16),Buffer.alloc(16),0),{code:'INVALID_REQUEST'});
});
