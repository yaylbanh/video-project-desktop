'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const {EventEmitter}=require('node:events');
const {PassThrough,Writable}=require('node:stream');
const path=require('node:path');
const {createNativeSigner}=require('./hgm-native-worker.cjs');
const {buildHgmPlayback}=require('./hgm-profile');
const identity={device_id:'7300000000000000001',iid:'7300000000000000002',cdid:'synthetic-test'};
const installation={java:'synthetic-java.exe',nativeDir:'synthetic-native',license:'test-static-sdk-license'};
function fakeProcess({hangInit=false,hangSign=false,badHeaders=false}={}){
  const child=new EventEmitter();child.stdout=new PassThrough();child.stderr=new PassThrough();
  const seen={inputs:[],killed:0,ended:0};let ended=false;
  const finish=()=>{if(!ended){ended=true;child.emit('close',0);}};
  child.stdin=new Writable({write(bytes,encoding,callback){
    const input=JSON.parse(String(bytes));seen.inputs.push(input);
    if('config'in input&&!hangInit)queueMicrotask(()=>child.stdout.write('{"ready":true,"mode":"local_native"}\n'));
    if('url'in input&&!hangSign)queueMicrotask(()=>child.stdout.write(JSON.stringify({signatures:{
      'X-Medusa':badHeaders?'unsafe\r\nheader':'test-medusa','X-Gorgon':'test-gorgon'}})+'\n'));
    callback();
  }});
  child.stdin.on('finish',()=>{seen.ended++;finish();});
  child.kill=()=>{seen.killed++;finish();return true;};
  return {child,seen};
}
test('owned SDK pipe uses exact string initialization, hidden Java, independent state, and safe headers',async()=>{
  const {child,seen}=fakeProcess();let invocation;
  const worker=createNativeSigner({identity,installation,spawnProcess:(...args)=>{invocation=args;return child;}});
  await worker.start();
  const config=JSON.parse(seen.inputs[0].config);
  assert.deepEqual(config,['8704','','','test-static-sdk-license','v04.10.03.04-bugfix','huawei_8704_64',
    identity.device_id,'',identity.iid,'','0','-1','99999',identity.device_id,'1',[],[]]);
  assert.equal(invocation[2].windowsHide,true);
  assert.equal(invocation[2].cwd,'synthetic-native');
  const state=invocation[1].find(x=>x.startsWith('-Dhgm.state=')).slice('-Dhgm.state='.length);
  assert.ok(path.resolve(state).startsWith(path.resolve(process.env.LOCALAPPDATA,'VideoProjectManager','hgm-native')+path.sep));
  const built=buildHgmPlayback(identity,['7708831247987903513']);
  assert.deepEqual(await worker.sign(built.url,built.stub),{'x-medusa':'test-medusa','x-gorgon':'test-gorgon'});
  assert.equal(seen.inputs[1].stub,built.stub);assert.equal(seen.inputs[1].url,built.url);
  await worker.close();await worker.close();assert.equal(seen.ended,1);assert.equal(seen.killed,0);
});
test('owned SDK timeout kills its child and close rejects an in-flight signer operation',async()=>{
  const timeout=fakeProcess({hangInit:true});
  const first=createNativeSigner({identity,installation,timeoutMs:20,spawnProcess:()=>timeout.child});
  await assert.rejects(first.start(),{code:'ETIMEDOUT'});assert.equal(timeout.seen.killed,1);await first.close();
  const pending=fakeProcess({hangSign:true});
  const second=createNativeSigner({identity,installation,spawnProcess:()=>pending.child});
  await second.start();const built=buildHgmPlayback(identity,['7708831247987903513']);
  const rejected=assert.rejects(second.sign(built.url,built.stub),{code:'NATIVE_WORKER_CLOSED'});
  await second.close();await rejected;assert.equal(pending.seen.ended,1);
});
test('native signature results cannot inject headers or sign another identity',async()=>{
  const {child}=fakeProcess({badHeaders:true});
  const worker=createNativeSigner({identity,installation,spawnProcess:()=>child});await worker.start();
  const built=buildHgmPlayback(identity,['7708831247987903513']);
  await assert.rejects(worker.sign(built.url,built.stub),{code:'NATIVE_INVALID_HEADERS'});
  const other=new URL(built.url);other.searchParams.set('device_id','123');
  await assert.rejects(worker.sign(other.href,built.stub),{code:'INVALID_REQUEST'});await worker.close();
});
