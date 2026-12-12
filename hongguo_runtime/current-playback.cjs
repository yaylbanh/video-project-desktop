// SPDX-License-Identifier: GPL-3.0-only
// Current single-episode protocol ported from N3urda/hongguoTV
// b993185f39c53ea99147f11b066e4ef3a7387ce1 MobilePlayback.kt.
// Returns an exact-episode model only; the existing media parser must still
// validate duration, encryption, destination, codec and requested resolution.
'use strict';

const crypto = require('node:crypto');
const {gzipSync} = require('node:zlib');
const ENDPOINT = 'https://reading.snssdk.com/novel/player/video_model/v1/';
const USER_AGENT = 'okhttp/4.12.0';
const MAX_MODEL_BYTES = 2 * 1024 * 1024;

function fail(code) { return Object.assign(new Error(code), {code}); }
function record(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }
function active(signal) { if (signal?.aborted) throw fail('ERR_CANCELED'); }
function defaultSigner(base,values,body,now) { return require('./playback-signature-v5').signPlaybackV5(base,values,body,now,{currentAppProtocol:true,nowMs:now}); }

function buildCurrentPlaybackRequest(vid, {identity, now = Date.now(), signer = defaultSigner} = {}) {
  if (typeof vid !== 'string' || !/^[0-9]{1,30}$/.test(vid) ||
      !record(identity) || !['device_id', 'iid'].every(key =>
        typeof identity[key] === 'string' && /^[1-9][0-9]{0,29}$/.test(identity[key])) ||
      typeof identity.cdid !== 'string' || !identity.cdid || identity.cdid.length > 128 ||
      /[\x00-\x20\x7f]/.test(identity.cdid) || !Number.isSafeInteger(now) || now <= 0 ||
      typeof signer !== 'function') throw fail('INVALID_REQUEST');
  // Deliberately copy only the registered anonymous identifiers. Account state,
  // arbitrary device fields and cookies cannot enter this request.
  const values = {
    aid:'8662',app_name:'novelread',version_code:'74732',version_name:'7.4.7.32',
    update_version_code:'74732',manifest_version_code:'74732',os:'android',ssmix:'a',
    channel:'update_64',device_platform:'android',device_type:'25053RT47C',device_brand:'Redmi',
    os_version:'16',os_api:'36',ac:'wifi',language:'zh',host_abi:'arm64-v8a',
    iid:identity.iid,cdid:identity.cdid,device_id:identity.device_id,_rticket:String(now),
  };
  const expectedValues = Object.entries(values);
  const payload = {video_id:vid,video_id_type:0,device_level:4,need_all_video_definition:true,
    need_mp4_align:false,use_os_player:false,video_platform:1024,source:4,from_video_id:''};
  const body = gzipSync(Buffer.from(JSON.stringify(payload), 'utf8'));
  const signed = signer(ENDPOINT, values, Buffer.from(body), now, {currentAppProtocol:true,nowMs:now});
  if (!record(signed) || typeof signed.url !== 'string' || !record(signed.headers) ||
      !Buffer.isBuffer(signed.body) || !signed.body.equals(body)) throw fail('SOURCE_INTEGRITY');
  let url;
  try { url = new URL(signed.url); } catch (_) { throw fail('SOURCE_INTEGRITY'); }
  if (url.origin + url.pathname !== ENDPOINT || url.username || url.password || url.hash ||
      Array.from(url.searchParams).length !== expectedValues.length) throw fail('SOURCE_INTEGRITY');
  for (const [key, value] of expectedValues) {
    const actual = url.searchParams.getAll(key);
    if (actual.length !== 1 || (key !== '_rticket' && actual[0] !== value)) throw fail('SOURCE_INTEGRITY');
    if (key === '_rticket' && (!/^[0-9]+$/.test(actual[0]) || !Number.isSafeInteger(Number(actual[0])) ||
        Number(actual[0]) < now || Number(actual[0]) > now + 1023)) throw fail('SOURCE_INTEGRITY');
  }
  const signature = {};
  const allowed = new Set(['x-khronos', 'x-helios', 'x-medusa', 'content-type', 'x-ss-stub']);
  for (const [key, value] of Object.entries(signed.headers)) {
    const name = key.toLowerCase();
    if (!allowed.has(name) || Object.hasOwn(signature, name) || typeof value !== 'string' ||
        !value || value.length > 16384 || /[\r\n\x00]/.test(value)) throw fail('SOURCE_INTEGRITY');
    signature[name] = value;
  }
  const digest = crypto.createHash('md5').update(body).digest('hex').toUpperCase();
  if (signature['x-khronos'] !== String(Math.floor(now / 1000)) ||
      !signature['x-helios'] || !signature['x-medusa'] ||
      signature['x-ss-stub'] !== digest || signature['content-type'] !== 'application/json; charset=utf-8')
    throw fail('SOURCE_INTEGRITY');
  return {url: signed.url, method: 'POST', body,
    headers: {'User-Agent': USER_AGENT, Accept: 'application/json', 'Content-Encoding': 'gzip', ...signature}};
}

function selectCurrentPlaybackModel(payload, vid) {
  if (!record(payload)) throw fail('INVALID_RESPONSE');
  // Neither capitalization may hide a nonzero business rejection.
  let malformedStatus = false;
  for (const key of ['code', 'Code']) {
    if (!Object.hasOwn(payload, key)) continue;
    const raw = payload[key];
    if ((typeof raw !== 'number' && (typeof raw !== 'string' || !/^-?[0-9]+$/.test(raw))) ||
        !Number.isSafeInteger(Number(raw))) { malformedStatus = true; continue; }
    if (Number(raw) !== 0) throw fail('BUSINESS_REJECTED');
  }
  if (malformedStatus || !record(payload.data)) throw fail('INVALID_RESPONSE');
  for (const key of ['episode_id','video_id']) {
    if (Object.hasOwn(payload.data,key) && String(payload.data[key]) !== vid) throw fail('INVALID_RESPONSE');
  }
  // One request carries one numeric episode ID, so the direct model is bound to
  // that request. A VOD model's video_id is a separate opaque media identifier.
  let model;
  if (Object.hasOwn(payload.data,'video_model')) model=payload.data.video_model;
  else {
    const entries=Object.hasOwn(payload.data,'1004')?payload.data['1004']:payload.data;
    if(!record(entries)) throw fail('INVALID_RESPONSE');
    if(!Object.hasOwn(entries,vid)||!record(entries[vid])||!Object.hasOwn(entries[vid],'video_model')) throw fail('MISSING_MODEL');
    model=entries[vid].video_model;
  }
  if (typeof model === 'string') {
    if (Buffer.byteLength(model, 'utf8') > MAX_MODEL_BYTES) throw fail('RESPONSE_TOO_LARGE');
    try { model = JSON.parse(model); } catch (_) { throw fail('INVALID_RESPONSE'); }
  }
  if (!record(model) || !Object.keys(model).length) throw fail('INVALID_RESPONSE');
  return model;
}

async function fetchCurrentPlaybackModel(vid, {identity, requestJson, signal,
    deadline = Date.now() + 12000, now = Date.now(), signer = defaultSigner} = {}) {
  active(signal);
  if (typeof requestJson !== 'function' || !Number.isFinite(deadline)) throw fail('INVALID_REQUEST');
  if (Date.now() >= deadline) throw fail('ETIMEDOUT');
  const request = buildCurrentPlaybackRequest(vid, {identity, now, signer});
  active(signal);
  if (Date.now() >= deadline) throw fail('ETIMEDOUT');
  const response = await requestJson(request.url,
    {method: request.method, headers: request.headers, data: request.body}, deadline, signal);
  active(signal);
  if (Date.now() >= deadline) throw fail('ETIMEDOUT');
  return selectCurrentPlaybackModel(response, vid);
}


function waitFor(ms, signal) {
  active(signal);
  return new Promise((resolve,reject)=>{
    const done=()=>{signal?.removeEventListener('abort',cancel);resolve();};
    const timer=setTimeout(done,ms);
    const cancel=()=>{clearTimeout(timer);signal?.removeEventListener('abort',cancel);reject(fail('ERR_CANCELED'));};
    signal?.addEventListener('abort',cancel,{once:true});
  });
}
function providerWide(error) {
  return error?.retryAfterPresent === true || error?.retryAfter > 0 ||
    [401,403,408,425,429,500,502,503,504].includes(error?.status) ||
    ['DEVICE_REGISTRATION_FAILED','ERR_CANCELED','ETIMEDOUT','ECONNABORTED','ERR_NETWORK',
      'SECURITY_BLOCKED','SOURCE_INTEGRITY','SERVER_WAIT','BUSINESS_REJECTED'].includes(error?.code) ||
    Boolean(error?.networkFailure);
}

function createCurrentPlayback({requestJson,parseModelResponse,
    registerDevice=require('./playback-device').registerPlaybackDevice,
    signer=defaultSigner,now=Date.now}={}) {
  if(typeof requestJson!=='function'||typeof parseModelResponse!=='function'||
      typeof registerDevice!=='function'||typeof signer!=='function'||typeof now!=='function') throw fail('INVALID_REQUEST');
  let identity, registration, tail=Promise.resolve(), lastStarted=0, closed=false, blocked;
  let retryUntil=0, retryError;
  const closing=new AbortController();
  async function registered(signal) {
    active(signal);
    if(identity)return identity;
    if(!registration)registration=Promise.resolve().then(()=>registerDevice(requestJson,{signal}))
      .then(value=>{identity=value;return value;}).finally(()=>{registration=undefined;});
    return registration;
  }
  async function perform(videos,options,deadline) {
    const controller=new AbortController();
    const remaining=deadline-now();
    if(remaining<=0)throw fail('ETIMEDOUT');
    const timer=setTimeout(()=>controller.abort(),remaining);
    const signals=[controller.signal,closing.signal];if(options.signal)signals.push(options.signal);
    const signal=AbortSignal.any(signals), results={};
    const remainder=(error,rememberWait=true)=>{
      if(options.signal?.aborted||closed)error=fail('ERR_CANCELED');
      else if(controller.signal.aborted)error=fail('ETIMEDOUT');
      if(rememberWait&&Number.isFinite(error?.retryAfter)&&error.retryAfter>0) {
        retryUntil=now()+Math.min(31*86400,error.retryAfter)*1000;
        retryError=error;
      }
      if([401,403].includes(error?.status)||error?.code==='BUSINESS_REJECTED'||
          (error?.retryAfterPresent===true&&!error?.retryAfter))blocked=error;
      for(const vid of videos)if(!Object.hasOwn(results,vid))results[vid]={ok:false,error};
      return results;
    };
    try {
      if(closed)throw fail('ERR_CANCELED');
      if(blocked)throw blocked;
      if(retryUntil>now()) {
        // Return the remaining provider wait without extending it on each call.
        // Keep the accepted identity and do not issue registration or playback.
        return remainder(Object.assign(fail(retryError.code),retryError,{
          retryAfter:Math.max(1,Math.ceil((retryUntil-now())/1000)),
        }),false);
      }
      retryUntil=0;retryError=undefined;
      const accepted=await registered(signal);
      for(const vid of videos) {
        active(signal);
        if(now()>=deadline)throw fail('ETIMEDOUT');
        const delay=lastStarted+1000-now();
        if(delay>0) {
          if(now()+delay>=deadline)throw fail('ETIMEDOUT');
          await waitFor(delay,signal);
        }
        lastStarted=now();
        try {
          const model=await fetchCurrentPlaybackModel(vid,{identity:accepted,requestJson,signal,
            deadline,now:now(),signer});
          const media=await parseModelResponse(model,vid,options,deadline,signal);
          active(signal);
          if(now()>=deadline)throw fail('ETIMEDOUT');
          if(!record(media)||media.source!=='app'||media.vid!==vid)throw fail('INVALID_RESPONSE');
          results[vid]={ok:true,media};
        } catch(error) {
          if(providerWide(error))return remainder(error);
          results[vid]={ok:false,error};
        }
      }
      return results;
    } catch(error) { return remainder(error); }
    finally { clearTimeout(timer); }
  }
  function fetchMany(videos,options={}) {
    if(!Array.isArray(videos)||!videos.length||videos.length>10||new Set(videos).size!==videos.length||
        videos.some(vid=>typeof vid!=='string'||! /^[1-9][0-9]{7,23}$/.test(vid))||
        !['auto','prefer1080','1080p','720p'].includes(options.quality??'auto')||
        (options.timeout_ms!==undefined&&(!Number.isInteger(options.timeout_ms)||options.timeout_ms<1000||options.timeout_ms>120000)))return Promise.reject(fail('INVALID_REQUEST'));
    if(closed)return Promise.reject(fail('ERR_CANCELED'));
    const deadline=now()+(options.timeout_ms??45000);
    const task=tail.then(()=>perform(videos.slice(),options,deadline));
    tail=task.catch(()=>{});return task;
  }
  async function fetch(vid,options={}) {
    const result=(await fetchMany([vid],options))[vid];
    if(!result?.ok)throw result?.error||fail('MISSING_MODEL');
    return result.media;
  }
  async function close(){closed=true;closing.abort();await tail;}
  return {fetch,fetchMany,close};
}

module.exports={buildCurrentPlaybackRequest,selectCurrentPlaybackModel,fetchCurrentPlaybackModel,
  createCurrentPlayback,ENDPOINT,USER_AGENT};
