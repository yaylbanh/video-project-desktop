// Trusted Node host only; keeps one process-local anonymous HGM identity and
// one serialized SDK worker. No HG user account or installed profile is read.
'use strict';
const {buildHgmRegistration,parseRegistration,buildHgmPlayback}=require('./hgm-profile');
const {resolveInstalledRuntime,createNativeSigner}=require('./hgm-native-worker.cjs');
const {abortError,throwIfAborted,boundedSignal}=require('./request-signal');
const {normalizeDownloadQuality}=require('./download-quality');
const MAX_MODEL_BYTES=2*1024*1024;
function fail(code){return Object.assign(new Error(code),{code});}
function record(value){return value!==null&&typeof value==='object'&&!Array.isArray(value);}
function selectHgmModel(payload,vid){
  if(!record(payload))throw fail('INVALID_RESPONSE');
  let invalidStatus=false;
  for(const key of ['code','Code','status_code']){
    if(!Object.hasOwn(payload,key))continue;
    const value=payload[key];
    if(!['number','string'].includes(typeof value)||!/^[-]?\d+$/.test(String(value))||!Number.isSafeInteger(Number(value)))
      {invalidStatus=true;continue;}
    if(Number(value)!==0)throw fail('BUSINESS_REJECTED');
  }
  if(invalidStatus||!record(payload.data))throw fail('INVALID_RESPONSE');
  const data=payload.data;
  const entries=Object.hasOwn(data,'video_model_data')?data.video_model_data:Object.hasOwn(data,'1004')?data['1004']:data;
  if(!record(entries)||!Object.hasOwn(entries,vid)||!record(entries[vid])||!Object.hasOwn(entries[vid],'video_model'))throw fail('MISSING_MODEL');
  let model=entries[vid].video_model;
  if(typeof model==='string'){
    if(Buffer.byteLength(model)>MAX_MODEL_BYTES)throw fail('RESPONSE_TOO_LARGE');
    try{model=JSON.parse(model);}catch{throw fail('INVALID_RESPONSE');}
  }
  if(!record(model)||!Object.keys(model).length)throw fail('INVALID_RESPONSE');
  return model;
}

function createHgmPlayback({requestJson,parseModelResponse,runtimeResolver=resolveInstalledRuntime,signerFactory=createNativeSigner}={}){
  if(typeof requestJson!=='function'||typeof parseModelResponse!=='function')throw fail('INVALID_REQUEST');
  let installation,identity=null,signer=null,queue=Promise.resolve(),closed=false,activeController=null;
  let retryAfter=0,registrationFailure=null,disposal=Promise.resolve();
  function available(){
    if(closed)return false;
    if(installation===undefined)installation=runtimeResolver();
    return Boolean(installation);
  }
  async function disposeSigner(){
    const current=signer;signer=null;
    if(current)disposal=disposal.then(()=>current.close(),()=>current.close());
    await disposal;
  }
  async function register(signal){
    if(identity)return identity;
    if(Date.now()<retryAfter)throw registrationFailure;
    const request=boundedSignal(signal,8000);
    try{
      const built=buildHgmRegistration();
      const response=await requestJson(built.url,{method:built.method,headers:built.headers,data:built.data,
        preserveLargeIntegerFields:['device_id','install_id']},Date.now()+8000,request.signal);
      throwIfAborted(request.signal);
      identity=Object.freeze(parseRegistration(response,built.seed));
      retryAfter=0;registrationFailure=null;
      return identity;
    }catch(error){
      if(request.signal.aborted)error=abortError(request.signal);
      if(error.code==='ERR_CANCELED')throw error;
      // Share a failed initial registration briefly; a valid identity is never
      // replaced in response to empty models or a server rejection.
      const result=fail('DEVICE_REGISTRATION_FAILED');
      const status=Number(error.status);
      result.registrationFailure=Number.isInteger(status)&&status>=300&&status<=599?'HTTP_'+status:
        ['ETIMEDOUT','ECONNABORTED'].includes(error.code)?'TIMEOUT':
        ['EMPTY_RESPONSE','BUSINESS_REJECTED','SECURITY_BLOCKED'].includes(error.code)?error.code:'INVALID_RESPONSE';
      registrationFailure=result;retryAfter=Date.now()+10000;
      throw result;
    }finally{request.dispose();}
  }
  async function perform(vid,options){
    if(closed)throw fail('RUNTIME_ERROR');
    throwIfAborted(options.signal);
    if(!available())throw fail('RUNTIME_ERROR');
    const controller=new AbortController();activeController=controller;
    const cancel=()=>controller.abort(options.signal?.reason);
    options.signal?.addEventListener('abort',cancel,{once:true});
    if(options.signal?.aborted)cancel();
    const onAbort=()=>{void disposeSigner();};
    controller.signal.addEventListener('abort',onAbort,{once:true});
    let request;
    try{
      const registered=await register(controller.signal);
      throwIfAborted(controller.signal);
      if(!signer){
        await disposal;
        throwIfAborted(controller.signal);
        signer=signerFactory({identity:registered,installation});
        await signer.start();
        throwIfAborted(controller.signal);
      }
      const deadline=Date.now()+12000;
      request=boundedSignal(controller.signal,12000);
      // Cancellation must interrupt a pending SDK operation, not only HTTP.
      const cancelSdk=()=>{void disposeSigner();};
      request.signal.addEventListener('abort',cancelSdk,{once:true});
      try{
        const built=buildHgmPlayback(registered,[vid],{contentType:1004});
        const headers=await signer.sign(built.url,built.stub);
        throwIfAborted(request.signal);
        const response=await requestJson(built.url,{method:built.method,headers:{...built.headers,...headers},data:built.data},deadline,request.signal);
        throwIfAborted(request.signal);
        const model=selectHgmModel(response,vid);
        return await parseModelResponse(model,vid,options,deadline,request.signal);
      }finally{request.signal.removeEventListener('abort',cancelSdk);}
    }catch(error){
      if(request?.signal.aborted)error=abortError(request.signal);
      else if(controller.signal.aborted)error=abortError(controller.signal);
      if(['ERR_CANCELED','ETIMEDOUT','ECONNABORTED'].includes(error.code)||String(error.code||'').startsWith('NATIVE_'))await disposeSigner();
      if(['NATIVE_INVALID_HEADERS','NATIVE_OUTPUT_LIMIT','NATIVE_INIT_REJECTED'].includes(error.code))throw fail('SOURCE_INTEGRITY');
      if(['NATIVE_WORKER_IO','NATIVE_WORKER_EXITED','NATIVE_WORKER_START_FAILED'].includes(error.code))throw fail('ERR_NETWORK');
      if(String(error.code||'').startsWith('NATIVE_'))throw fail('RUNTIME_ERROR');
      throw error;
    }finally{
      request?.dispose();controller.signal.removeEventListener('abort',onAbort);
      options.signal?.removeEventListener('abort',cancel);
      if(activeController===controller)activeController=null;
    }
  }
  function fetch(vid,options={}){
    if(typeof vid!=='string'||!/^\d{1,24}$/.test(vid)||!/[1-9]/.test(vid))return Promise.reject(fail('INVALID_REQUEST'));
    try{normalizeDownloadQuality(options.quality);}catch{return Promise.reject(fail('INVALID_REQUEST'));}
    if(closed)return Promise.reject(fail('RUNTIME_ERROR'));
    if(options.signal?.aborted)return Promise.reject(abortError(options.signal));
    const task=queue.then(()=>perform(vid,options));
    queue=task.catch(()=>{});
    if(!options.signal)return task;
    // A queued caller cancels immediately without touching an unrelated active
    // SDK operation. Its queued perform() later observes the aborted signal.
    return new Promise((resolve,reject)=>{
      const cancel=()=>reject(abortError(options.signal));
      options.signal.addEventListener('abort',cancel,{once:true});
      task.then(value=>{options.signal.removeEventListener('abort',cancel);resolve(value);},
        error=>{options.signal.removeEventListener('abort',cancel);reject(error);});
      if(options.signal.aborted)cancel();
    });
  }
  async function close(){
    closed=true;activeController?.abort();
    await disposeSigner();await queue;identity=null;
  }
  return {available,fetch,close};
}
module.exports={createHgmPlayback,selectHgmModel};
