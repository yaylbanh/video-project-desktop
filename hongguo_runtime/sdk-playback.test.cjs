'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {EventEmitter}=require('node:events');
const {PassThrough}=require('node:stream');
const fs=require('node:fs');
const path=require('node:path');
const os=require('node:os');
const crypto=require('node:crypto');
const {spawn}=require('node:child_process');
const {createSdkPlayback,safeHelperError,verifiedExecutable}=require('./sdk-playback.cjs');
const VID='7710253370904169534';
function fixture(reply) {
  let starts=0,kills=0;const lines=[];let child;
  const adapter=createSdkPlayback({executable:()=>'/fixture/helper.exe',
    spawnProcess:()=>{starts++;child=new EventEmitter();child.stdin=new PassThrough();child.stdout=new PassThrough();
      child.kill=()=>{kills++;return true;};
      child.stdin.on('data',chunk=>{const request=JSON.parse(chunk);lines.push(request);queueMicrotask(()=>reply(request,child));});return child;},
    parseModelResponse:async(model,vid,options)=>({source:'app',vid,quality:options.quality,marker:model.marker}),
  });
  return {adapter,lines,get starts(){return starts;},get kills(){return kills;},get child(){return child;}};
}
function success(request,child,extra={}) { child.stdout.write(JSON.stringify({id:request.id,ok:true,video_id:request.video_id,model:{marker:'selected'},userAgent:'SDK fixture',...extra})+'\n'); }
function batchSuccess(request,child,changes={}) {
  const results=Object.fromEntries(request.video_ids.map(video=>[video,{ok:true,model:{marker:video},userAgent:'SDK fixture'}]));
  Object.assign(results,changes);child.stdout.write(JSON.stringify({id:request.id,ok:true,results})+'\n');
}

test('ten transfers use protocol groups8+2 in one helper with exact ID mapping',async()=>{
  const videos=Array.from({length:10},(_,i)=>String(7710253370904169500n+BigInt(i)));
  const f=fixture(batchSuccess);const results=await f.adapter.fetchMany(videos,{quality:'prefer1080',timeout_ms:120000});
  assert.deepEqual(f.lines.map(row=>row.video_ids.length),[8,2]);assert.equal(f.starts,1);
  for(const video of videos) {assert.equal(results[video].media.vid,video);assert.equal(results[video].media.marker,video);}
  assert.ok(f.lines[1].timeout_ms<f.lines[0].timeout_ms);await f.adapter.close();
});

test('missing model is isolated while second group cooldown preserves first eight',async()=>{
  const videos=Array.from({length:10},(_,i)=>String(7710253370904169500n+BigInt(i)));
  let calls=0;
  const f=fixture((request,child)=>{
    if(++calls===1) batchSuccess(request,child,{[videos[2]]:{ok:false,error:{code:'MISSING_MODEL'}}});
    else child.stdout.write(JSON.stringify({id:request.id,ok:false,error:{code:'HTTP_REJECTED',status:429,retry_after:120,retry_after_present:true}})+'\n');
  });
  const results=await f.adapter.fetchMany(videos);
  assert.equal(Object.values(results).filter(row=>row.ok).length,7);assert.equal(results[videos[2]].error.code,'MISSING_MODEL');
  assert.equal(results[videos[8]].error.status,429);assert.equal(results[videos[9]].error.retryAfter,120);
  await assert.rejects(f.adapter.fetchMany(videos),error=>error.status===429);assert.equal(f.lines.length,2);await f.adapter.close();
});

test('denial or cancellation in first group sends no second protocol request',async()=>{
  const videos=Array.from({length:10},(_,i)=>String(7710253370904169500n+BigInt(i)));
  for(const cancel of [false,true]) {
    const controller=new AbortController();
    const f=fixture((request,child)=>{if(cancel)controller.abort();else child.stdout.write(JSON.stringify({id:request.id,ok:false,error:{code:'HTTP_REJECTED',status:403}})+'\n');});
    const results=await f.adapter.fetchMany(videos,{signal:controller.signal});
    assert.equal(Object.keys(results).length,10);assert.ok(Object.values(results).every(row=>!row.ok));assert.equal(f.lines.length,1);
    if(cancel)assert.equal(results[videos[0]].error.workerFatal,true);
    await f.adapter.close();
  }
});

test('batch rejects duplicates, eleven IDs and unexpected response IDs before media parsing',async()=>{
  const f=fixture((request,child)=>batchSuccess(request,child,{'999999999':{ok:true,model:{},userAgent:'fixture'}}));
  for(const videos of [[VID,VID],Array.from({length:11},(_,i)=>String(7710253370904169500n+BigInt(i)))])
    await assert.rejects(f.adapter.fetchMany(videos),error=>error.code==='INVALID_REQUEST');
  assert.equal(f.starts,0);
  const result=await f.adapter.fetchMany([VID]);assert.equal(result[VID].error.code,'INVALID_RESPONSE');await f.adapter.close();
});

test('one helper serves cold and warm exact episodes in order with original quality',async()=>{
  const f=fixture(success);
  const first=f.adapter.fetch(VID,{quality:'prefer1080',timeout_ms:120000});
  const second=f.adapter.fetch('7710579073314999321',{quality:'1080p'});
  assert.equal((await first).quality,'prefer1080');assert.equal((await second).vid,'7710579073314999321');
  assert.equal(f.starts,1);assert.deepEqual(f.lines.map(x=>x.timeout_ms),[120000,45000]);
  await f.adapter.close();assert.equal(f.kills,1);
});

test('429 and Retry-After block later requests without new helper or identity',async()=>{
  const f=fixture((request,child)=>child.stdout.write(JSON.stringify({id:request.id,ok:false,error:{code:'HTTP_REJECTED',status:429,retry_after:120,retry_after_present:true,secret:'private'}})+'\n'));
  for(let i=0;i<2;i++) await assert.rejects(f.adapter.fetch(VID),error=>error.code==='HTTP_REJECTED'&&error.status===429&&error.retryAfter>=119&&!('secret' in error));
  assert.equal(f.lines.length,1);assert.equal(f.starts,1);await f.adapter.close();
});

test('ordinary HTTP timeout can recover in the same live SDK session',async()=>{
  let calls=0;
  const f=fixture((request,child)=>{
    if(++calls===1)child.stdout.write(JSON.stringify({id:request.id,ok:false,error:{code:'ETIMEDOUT'}})+'\n');
    else success(request,child);
  });
  await assert.rejects(f.adapter.fetch(VID),error=>error.code==='ETIMEDOUT'&&!error.workerFatal);
  assert.equal((await f.adapter.fetch(VID)).vid,VID);assert.equal(f.starts,1);assert.equal(f.kills,0);await f.adapter.close();
});

test('response must match exact requested episode and bounded helper line',async()=>{
  const wrong=fixture((request,child)=>success(request,child,{video_id:'7710579073314999321'}));
  await assert.rejects(wrong.adapter.fetch(VID),error=>error.code==='INVALID_RESPONSE');await wrong.adapter.close();
  const huge=fixture((_request,child)=>child.stdout.write(Buffer.alloc(2*1024*1024+1,65)));
  await assert.rejects(huge.adapter.fetch(VID),error=>error.code==='RESPONSE_TOO_LARGE');assert.equal(huge.kills,1);await huge.adapter.close();
});

test('cancellation kills active helper and cannot silently create another identity',async()=>{
  const controller=new AbortController();const f=fixture(()=>controller.abort());
  await assert.rejects(f.adapter.fetch(VID,{signal:controller.signal}),error=>error.code==='ERR_CANCELED'&&error.workerFatal===true);
  await assert.rejects(f.adapter.fetch(VID),error=>error.code==='ERR_CANCELED');
  assert.equal(f.starts,1);assert.equal(f.kills,1);await f.adapter.close();
});

test('helper error output excludes unknown values and preserves safe status',()=>{
  const error=safeHelperError({code:'TLS_ERROR',network_failure:'TLS',message:'signed://secret',retry_after:Infinity,status:403});
  assert.equal(error.code,'TLS_ERROR');assert.equal(error.networkFailure,'TLS');assert.equal(error.status,403);
  assert.equal(error.retryAfter,undefined);assert.equal(error.message,'TLS_ERROR');
});

test('helper bundle is checked against pinned hashes before execution',()=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'sdk-manifest-'));
  try {
    fs.mkdirSync(path.join(root,'sdk_helper'));
    const executable=path.join(root,'sdk_helper','python.exe');fs.writeFileSync(executable,'fixture');
    fs.writeFileSync(path.join(root,'sdk_helper','sdk_playback_helper.py'),'fixture');
    fs.writeFileSync(path.join(root,'source-manifest.json'),JSON.stringify(['python.exe','sdk_playback_helper.py'].map(name=>({file:'sdk_helper/'+name,sha256:crypto.createHash('sha256').update('fixture').digest('hex')}))));
    assert.equal(verifiedExecutable(root),executable);
    const extra=path.join(root,'sdk_helper','unlisted.py');fs.writeFileSync(extra,'fixture');assert.throws(()=>verifiedExecutable(root),error=>error.code==='SOURCE_INTEGRITY');fs.unlinkSync(extra);
    fs.writeFileSync(executable,'changed');assert.throws(()=>verifiedExecutable(root),error=>error.code==='SOURCE_INTEGRITY');
  } finally {fs.rmSync(root,{recursive:true,force:true});}
});

const packaged=path.join(__dirname,'sdk_helper','python.exe');
test('packaged helper exits on parent death while an operation is blocked', {skip:!fs.existsSync(packaged),timeout:15000},async()=>{
  const script=`const {spawn}=require('node:child_process'); const path=require('node:path'); const child=spawn(process.argv[1],['-I','-B',path.join(path.dirname(process.argv[1]),'sdk_playback_helper.py'),'--offline-block'],{stdio:['pipe','pipe','ignore'],windowsHide:true}); child.stdout.once('data',()=>process.stdout.write(String(child.pid)+'\\n')); child.stdin.write(JSON.stringify({id:1,video_id:'${VID}',timeout_ms:120000})+'\\n'); setInterval(()=>{},1000);`;
  const parent=spawn(process.execPath,['-e',script,packaged],{stdio:['ignore','pipe','ignore'],windowsHide:true});
  let helperPid;
  const alive=pid=>{try{process.kill(pid,0);return true;}catch{return false;}};
  try {
    helperPid=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('Helper did not enter blocked operation')),8000);parent.stdout.once('data',data=>{clearTimeout(timer);resolve(Number(data.toString().trim()));});parent.once('error',reject);});
    assert.ok(Number.isInteger(helperPid)&&helperPid>0);assert.ok(alive(helperPid));parent.kill();
    const deadline=Date.now()+4000;while(alive(helperPid)&&Date.now()<deadline) await new Promise(resolve=>setTimeout(resolve,50));
    assert.equal(alive(helperPid),false,'Helper must terminate on pipe EOF even during active work');
  } finally {parent.kill();if(helperPid&&alive(helperPid))process.kill(helperPid);}
});
