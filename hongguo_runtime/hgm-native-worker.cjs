// Trusted Node host only. Uses the user's existing, verified HG SDK locally;
// never modifies or redistributes its binaries, static config or device profiles.
'use strict';
const fs=require('node:fs');
const path=require('node:path');
const crypto=require('node:crypto');
const {spawn}=require('node:child_process');
const PINNED_FILES=Object.freeze({
  'hgm-native-worker.jar':'5974d60fac1fdb9372cc8c2bed6a064500f1042a2c7988a625f8f13481196654',
  'libmetasec_ml.so':'c6831ab265a0cb76dacfa3b7041e9ea0f706490106a74e12f39058671cc14fe3',
});
const SIGNATURE_HEADERS=new Set(['x-argus','x-gorgon','x-helios','x-khronos','x-ladon','x-medusa']);
function fail(code){return Object.assign(new Error(code),{code});}
function resolveInstalledRuntime(){
  try{
    if(!process.env.LOCALAPPDATA)return null;
    const runtime=path.join(process.env.LOCALAPPDATA,'HongguoDownloader','runtime','hgm-73532-af3fd4b62775186a');
    const nativeDir=path.join(runtime,'native');
    const java=path.join(runtime,'jre','bin','java.exe');
    if(!fs.statSync(java).isFile()||!fs.statSync(path.join(nativeDir,'deps')).isDirectory())return null;
    for(const [name,hash]of Object.entries(PINNED_FILES)){
      const bytes=fs.readFileSync(path.join(nativeDir,name));
      if(crypto.createHash('sha256').update(bytes).digest('hex')!==hash)return null;
    }
    const config=JSON.parse(fs.readFileSync(path.join(nativeDir,'sdk_config.json'),'utf8'));
    if(String(config.aid)!=='8704'||String(config.version_code)!=='73532'||config.package!=='com.kylin.read'
        ||typeof config.license!=='string'||!config.license||config.license.length>16384)return null;
    return {runtime,nativeDir,java,license:config.license};
  }catch{return null;}
}

function createNativeSigner({identity,installation,spawnProcess=spawn,timeoutMs=20000}={}){
  if(!installation||!identity||!['device_id','iid'].every(k=>typeof identity[k]==='string'&&/^[1-9]\d{0,29}$/.test(identity[k])))
    throw fail('NATIVE_RUNTIME_UNAVAILABLE');
  // Exact installed HG SDK init array, including string types and empty slots.
  const config=['8704','','',installation.license,'v04.10.03.04-bugfix','huawei_8704_64',
    identity.device_id,'',identity.iid,'','0','-1','99999',identity.device_id,'1',[],[]];
  const stateRoot=path.resolve(process.env.LOCALAPPDATA||process.cwd(),'VideoProjectManager','hgm-native');
  const state=path.join(stateRoot,`${process.pid}-${crypto.randomUUID()}`);
  let child=null,pending=null,buffer='',ready=false,closed=false,closing;
  function settleError(code){if(pending){const item=pending;pending=null;clearTimeout(item.timer);item.reject(fail(code));}}
  function killOwned(){child?.kill();}
  function output(chunk){
    buffer+=chunk.toString('utf8');
    if(Buffer.byteLength(buffer)>131072){settleError('NATIVE_OUTPUT_LIMIT');killOwned();return;}
    let end;
    while((end=buffer.indexOf('\n'))>=0){
      const line=buffer.slice(0,end).trim();buffer=buffer.slice(end+1);
      let value;try{value=JSON.parse(line);}catch{continue;}
      if(!value||typeof value!=='object'||Array.isArray(value)||!pending)continue;
      if(!('ready'in value)&&!('signatures'in value)&&!('error'in value))continue;
      const item=pending;pending=null;clearTimeout(item.timer);item.resolve(value);
    }
  }
  function exchange(value){
    if(closed||!child)throw fail('NATIVE_WORKER_CLOSED');
    if(pending)throw fail('NATIVE_WORKER_BUSY');
    return new Promise((resolve,reject)=>{
      pending={resolve,reject,timer:setTimeout(()=>{settleError('ETIMEDOUT');killOwned();},timeoutMs)};
      child.stdin.write(JSON.stringify(value)+'\n',error=>{if(error)settleError('NATIVE_WORKER_IO');});
    });
  }
  async function start(){
    if(child||closed)throw fail('NATIVE_WORKER_CLOSED');
    fs.mkdirSync(state,{recursive:true});
    const classpath=path.join(installation.nativeDir,'hgm-native-worker.jar')+';'+path.join(installation.nativeDir,'deps','*');
    try{child=spawnProcess(installation.java,['-Xms32m','-Xmx192m','-XX:ActiveProcessorCount=1',
      '-Dhgm.state='+state,'-cp',classpath,'HgmNativeWorker'],
      {cwd:installation.nativeDir,windowsHide:true,stdio:['pipe','pipe','pipe']});}
    catch{closed=true;throw fail('NATIVE_WORKER_START_FAILED');}
    process.once('exit',killOwned);
    child.stdout.on('data',output);
    // Native diagnostic output can contain signed data. Consume it privately.
    child.stderr.on('data',()=>{});
    child.stdin.on('error',()=>settleError('NATIVE_WORKER_IO'));
    child.on('error',()=>{closed=true;settleError('NATIVE_WORKER_START_FAILED');});
    child.on('close',()=>{closed=true;ready=false;process.removeListener('exit',killOwned);settleError('NATIVE_WORKER_EXITED');});
    const response=await exchange({config:JSON.stringify(config)});
    if(response.ready!==true||response.mode!=='local_native')throw fail('NATIVE_INIT_REJECTED');
    ready=true;
  }
  async function sign(url,stub){
    if(!ready)throw fail('NATIVE_WORKER_NOT_READY');
    let target;try{target=new URL(url);}catch{throw fail('INVALID_REQUEST');}
    if(target.origin!=='https://api5-normal-sinfonlinea.fqnovel.com'
        ||target.pathname!=='/novel/player/multi_video_model/v1/'||target.username||target.password||target.hash
        ||target.searchParams.get('aid')!=='8704'||target.searchParams.get('device_id')!==identity.device_id
        ||target.searchParams.get('iid')!==identity.iid||typeof stub!=='string'||!/^[A-F0-9]{32}$/.test(stub)||url.length>16384)
      throw fail('INVALID_REQUEST');
    const response=await exchange({url,stub});
    if(!response.signatures||typeof response.signatures!=='object'||Array.isArray(response.signatures))throw fail('NATIVE_SIGNING_FAILED');
    const headers={};
    for(const [key,value]of Object.entries(response.signatures)){
      const name=key.toLowerCase();
      if(!SIGNATURE_HEADERS.has(name)||Object.hasOwn(headers,name)||typeof value!=='string'||!value||value.length>16384||/[\r\n\x00]/.test(value))
        throw fail('NATIVE_INVALID_HEADERS');
      headers[name]=value;
    }
    if(!headers['x-medusa']||!headers['x-gorgon'])throw fail('NATIVE_INVALID_HEADERS');
    return headers;
  }
  async function close(){
    if(closing)return closing;
    ready=false;settleError('NATIVE_WORKER_CLOSED');
    closing=(async()=>{
      if(child&&!closed)await new Promise(resolve=>{
        let done=false;
        const finish=()=>{if(done)return;done=true;clearTimeout(timer);resolve();};
        const timer=setTimeout(()=>{killOwned();finish();},1000);
        child.once('close',finish);
        try{child.stdin.end();}catch{killOwned();finish();}
      });
      closed=true;process.removeListener('exit',killOwned);
    })();
    return closing;
  }
  return {start,sign,close};
}
module.exports={resolveInstalledRuntime,createNativeSigner};
