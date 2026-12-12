// SPDX-License-Identifier: GPL-3.0-only
// Local JSON-lines adapter; reviewed source hashes and modifications are in the manifest/NOTICE.
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const vm = require('node:vm');

const MAX_RESPONSE = 2 * 1024 * 1024;
const MAX_REQUEST = 1024 * 1024;
const MAX_LINE = 8192;
const MAX_QUEUE = 16;
// Source metadata requests are independent from the parallel CDN transfers.
// Keep starts serialized with a small gap. Provider cooldowns are enforced by
// transport/queue recovery; successful requests must not pay that failure delay.
const MIN_SOURCE_INTERVAL_MS = 1000;
const MODULES = new Set(['./app-source', './playback-device', './playback-signature', './mobile-playback-v5', './playback-signature-v5', './request-signal', './download-quality', './sm3']);
const moduleCache = new Map();
const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, 'source-manifest.json'), 'utf8'));
const fingerprints = new Map(manifest.map(item => [item.file, item.sha256]));
let serverRetryUntil = 0;
let serverRetryStatus = 0;

function retryAfterSeconds(value, now = Date.now()) {
  if (typeof value !== 'string' || value.length > 128 || !value.trim()) return 0;
  const raw = value.trim();
  const seconds = /^\d+$/.test(raw) ? Number(raw) : (Date.parse(raw) - now) / 1000;
  return Number.isFinite(seconds) && seconds > 0 ? Math.min(31 * 86400, Math.ceil(seconds)) : 0;
}

function failure(code) { return Object.assign(new Error(code), { code }); }

function checkedEndpoint(value) {
  let url;
  try { url = new URL(value); } catch (_) { throw failure('SECURITY_BLOCKED'); }
  if (url.protocol !== 'https:' || url.username || url.password || (url.port && url.port !== '443') ||
      !['fqnovel.com', 'snssdk.com'].some(domain => url.hostname === domain || url.hostname.endsWith('.' + domain))) {
    throw failure('SECURITY_BLOCKED');
  }
  return url;
}

// Minimal axios-compatible transport. No cookies, profiles, environment proxy
// credentials, files, telemetry or redirects are read or sent by this adapter.
async function transport(config) {
  const url = checkedEndpoint(config.url);
  const method = config.method || 'GET';
  if (!['GET', 'POST'].includes(method)) throw failure('SECURITY_BLOCKED');
  const body = config.data == null ? undefined : config.data;
  if (body !== undefined && !Buffer.isBuffer(body) && typeof body !== 'string') throw failure('INVALID_REQUEST');
  if (body !== undefined && Buffer.byteLength(body) > MAX_REQUEST) throw failure('INVALID_REQUEST');
  // Honor a provider cooldown across requests and fallback routes without
  // mutating the reviewed upstream modules or sleeping past the caller budget.
  if (serverRetryUntil > Date.now()) {
    const headers = serverRetryStatus === 200
      ? {'retry-after': String(Math.ceil((serverRetryUntil - Date.now()) / 1000))} : {};
    return {status: serverRetryStatus, headers, data: ''};
  }
  const timeout = Math.max(1, Math.min(90000, Number(config.timeout) || 8000));
  const own = new AbortController();
  const timeoutHandle = setTimeout(() => own.abort(), timeout);
  const signal = config.signal ? AbortSignal.any([config.signal, own.signal]) : own.signal;
  let reader;
  try {
    const response = await fetch(url, {method, headers: config.headers, body, signal, redirect: 'manual'});
    if ([429, 503].includes(response.status)) {
      const seconds = retryAfterSeconds(response.headers.get('retry-after'));
      if (seconds) {
        serverRetryUntil = Date.now() + seconds * 1000;
        serverRetryStatus = response.status;
      }
    }
    const declaredLength = Number(response.headers.get('content-length'));
    if (Number.isFinite(declaredLength) && declaredLength > MAX_RESPONSE) {
      await response.body?.cancel();
      throw failure('RESPONSE_TOO_LARGE');
    }
    const chunks = [];
    let length = 0;
    if (response.body) {
      reader = response.body.getReader();
      while (true) {
        const part = await reader.read();
        if (part.done) break;
        length += part.value.byteLength;
        if (length > MAX_RESPONSE) {
          await reader.cancel();
          throw failure('RESPONSE_TOO_LARGE');
        }
        chunks.push(Buffer.from(part.value));
      }
    }
    const data = Buffer.concat(chunks, length).toString('utf8');
    if (response.status === 200 && !data.trim()) {
      const seconds = retryAfterSeconds(response.headers.get('retry-after'));
      if (seconds) {
        serverRetryUntil = Date.now() + seconds * 1000;
        serverRetryStatus = 200;
      }
    }
    return {status: response.status, headers: Object.fromEntries(response.headers), data};
  } catch (error) {
    if (config.signal?.aborted) throw failure('ERR_CANCELED');
    if (own.signal.aborted) throw failure('ETIMEDOUT');
    const allowed = ['SECURITY_BLOCKED', 'INVALID_REQUEST', 'RESPONSE_TOO_LARGE', 'ENOTFOUND', 'EAI_AGAIN', 'ECONNRESET',
      'ECONNREFUSED', 'EHOSTUNREACH', 'ENETUNREACH', 'EPIPE', 'ETIMEDOUT', 'CERT_HAS_EXPIRED', 'CERT_NOT_YET_VALID',
      'DEPTH_ZERO_SELF_SIGNED_CERT', 'SELF_SIGNED_CERT_IN_CHAIN', 'UNABLE_TO_VERIFY_LEAF_SIGNATURE',
      'UNABLE_TO_GET_ISSUER_CERT', 'UNABLE_TO_GET_ISSUER_CERT_LOCALLY', 'ERR_TLS_CERT_ALTNAME_INVALID'];
    const code = error?.cause?.code || error?.code;
    throw failure(allowed.includes(code) ? code : 'ERR_NETWORK');
  } finally {
    clearTimeout(timeoutHandle);
    reader?.releaseLock();
  }
}

function loadModule(name) {
  if (name === 'axios') return transport;
  if (name === 'node:crypto' || name === 'node:zlib') return require(name);
  if (!MODULES.has(name)) throw failure('UNSUPPORTED_MODULE');
  if (moduleCache.has(name)) return moduleCache.get(name).exports;
  const filename = name.slice(2) + '.js';
  const source = fs.readFileSync(path.join(__dirname, filename));
  if (crypto.createHash('sha256').update(source).digest('hex') !== fingerprints.get(filename)) throw failure('SOURCE_INTEGRITY');
  const module = {exports: {}};
  moduleCache.set(name, module);
  const context = vm.createContext({require: loadModule, module, exports: module.exports, Buffer, URL, AbortController,
    setTimeout, clearTimeout, console: Object.freeze({log(){},warn(){},error(){}})});
  new vm.Script(source.toString('utf8'), {filename}).runInContext(context, {timeout: 5000});
  return module.exports;
}

// Local process adapter only: filesystem/process access is not granted to the
// upstream VM modules. Review every local adapter before requiring any of them.
function loadNativePlayback(app) {
  for (const filename of ['hgm-playback.cjs', 'hgm-native-worker.cjs', 'hgm-profile.js']) {
    const source = fs.readFileSync(path.join(__dirname, filename));
    if (crypto.createHash('sha256').update(source).digest('hex') !== fingerprints.get(filename)) throw failure('SOURCE_INTEGRITY');
  }
  return require('./hgm-playback.cjs').createHgmPlayback({
    requestJson: app.requestJson, parseModelResponse: app.resolveAppModel,
  });
}

function loadSdkPlayback(app) {
  const filename = 'sdk-playback.cjs';
  const source = fs.readFileSync(path.join(__dirname, filename));
  if (crypto.createHash('sha256').update(source).digest('hex') !== fingerprints.get(filename)) throw failure('SOURCE_INTEGRITY');
  return require('./sdk-playback.cjs').createSdkPlayback({parseModelResponse: app.resolveAppModel});
}

function loadCurrentPlayback(app) {
  const filename = 'current-playback.cjs';
  const source = fs.readFileSync(path.join(__dirname, filename));
  if (crypto.createHash('sha256').update(source).digest('hex') !== fingerprints.get(filename)) throw failure('SOURCE_INTEGRITY');
  return require('./current-playback.cjs').createCurrentPlayback({
    requestJson: app.requestJson, parseModelResponse: app.resolveAppModel,
    registerDevice: loadModule('./playback-device').registerPlaybackDevice,
    signer: loadModule('./playback-signature-v5').signPlaybackV5,
  });
}

function createPlaybackResolver(app, primaryFactory = loadCurrentPlayback, sdkFactory = loadSdkPlayback) {
  let primary, sdk;
  const selected = options => options?.provider === 'sdk'
    ? (sdk ||= sdkFactory(app)) : (primary ||= primaryFactory(app));
  return {
    fetch: (vid, options) => selected(options).fetch(vid, options),
    fetchMany: (vids, options) => selected(options).fetchMany(vids, options),
    close: async () => { await Promise.all([primary?.close(), sdk?.close()]); },
  };
}

function validateRequest(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw failure('INVALID_REQUEST');
  const id = value.id;
  if (!(typeof id === 'string' && id.length > 0 && id.length <= 128) && !(typeof id === 'number' && Number.isSafeInteger(id))) throw failure('INVALID_REQUEST');
  const batch = Object.hasOwn(value, 'video_ids');
  const videos = batch ? value.video_ids : [value.video_id];
  if ((batch && Object.hasOwn(value,'video_id')) || !Array.isArray(videos) || videos.length < 1 || videos.length > 10 ||
      new Set(videos).size !== videos.length || videos.some(vid => typeof vid !== 'string' || !/^[1-9]\d{0,29}$/.test(vid))) throw failure('INVALID_REQUEST');
  if (!['auto', 'prefer1080', '720p', '1080p'].includes(value.quality ?? 'auto')) throw failure('INVALID_REQUEST');
  if (!['current', 'sdk'].includes(value.provider ?? 'current')) throw failure('INVALID_REQUEST');
  if (value.timeout_ms !== undefined && (!Number.isInteger(value.timeout_ms) || value.timeout_ms < 1000 || value.timeout_ms > 120000)) throw failure('INVALID_REQUEST');
  return {id, ...(batch ? {video_ids:videos.slice()} : {video_id:value.video_id}), quality: value.quality ?? 'auto', provider:value.provider ?? 'current', timeout_ms: value.timeout_ms ?? 45000};
}

const ERROR_MESSAGES = {
  INVALID_REQUEST: 'Invalid request. Supply id, video_id as a decimal string, and quality auto/prefer1080/720p/1080p.',
  QUEUE_FULL: 'Too many pending requests.',
  REQUEST_TOO_LARGE: 'Input line exceeds 8192 bytes.',
  SOURCE_INTEGRITY: 'Bundled source checksum does not match the reviewed version.',
  DEVICE_REGISTRATION_FAILED: 'The source could not register an anonymous playback device. Try again later.',
  BUSINESS_REJECTED: 'The source declined this episode.',
  EMPTY_RESPONSE: 'The source returned an empty response.',
  MISSING_MODEL: 'The source did not return the selected episode.',
  INVALID_RESPONSE: 'The source returned incomplete or invalid playback metadata.',
  NO_COMPATIBLE_SOURCE: 'No compatible playback source is available for this episode.',
  QUALITY_UNAVAILABLE: 'The requested resolution is unavailable.',
  SECURITY_BLOCKED: 'The source returned an unsupported destination.',
  ETIMEDOUT: 'Playback metadata request timed out.',
  ERR_CANCELED: 'Playback metadata request was cancelled.',
  ERR_NETWORK: 'Could not connect to the playback source.',
  TLS_ERROR: 'The playback source TLS certificate could not be verified.',
  HTTP_REJECTED: 'The playback source declined the request.',
  SERVER_WAIT: 'The playback source requested a wait before trying again.',
  RUNTIME_MITIGATION_INCOMPATIBLE: 'The bundled SDK could not run with the current process protections.',
};

function safeError(error) {
  const rawCode = typeof error?.code === 'string' && /^[A-Z0-9_]{1,48}$/.test(error.code) ? error.code : 'RUNTIME_ERROR';
  const code = ({SERVER_WAIT:'EMPTY_RESPONSE',HTTP_REJECTED:'RUNTIME_ERROR',TLS_ERROR:'UNABLE_TO_VERIFY_LEAF_SIGNATURE',
    RUNTIME_MITIGATION_INCOMPATIBLE:'SOURCE_INTEGRITY'})[rawCode] || rawCode;
  const result = {code, message: ERROR_MESSAGES[code] || 'Playback metadata request failed.'};
  if (error?.workerFatal === true) result.worker_fatal = true;
  if (error?.retryAfterPresent === true) result.retry_after_present = true;
  if (/^(HTTP_[345]\d{2}|TIMEOUT|NETWORK_ERROR|EMPTY_RESPONSE|INVALID_RESPONSE|BUSINESS_REJECTED|SECURITY_BLOCKED|UNKNOWN)$/.test(error?.registrationFailure || '')) result.registration_failure = error.registrationFailure;
  if (['DNS','CONNECTION','TLS'].includes(error?.networkFailure)) result.network_failure = error.networkFailure;
  if (Number.isInteger(error?.status) && error.status >= 200 && error.status <= 599) result.status = error.status;
  if (Number.isInteger(error?.retryAfter) && error.retryAfter > 0 && error.retryAfter <= 31 * 86400) result.retry_after = error.retryAfter;
  if (serverRetryUntil > Date.now()) {
    result.retry_after = Math.ceil((serverRetryUntil - Date.now()) / 1000);
    if (!result.status) result.status = serverRetryStatus;
  }
  return result;
}

function responseId(value) {
  return (typeof value?.id === 'string' && value.id.length <= 128) || Number.isSafeInteger(value?.id) ? value.id : null;
}

function requestFailure(error, signal) {
  return signal?.aborted ? Object.assign(failure('ETIMEDOUT'), {workerFatal:error?.workerFatal === true}) : error;
}

function startWorker() {
  const queue = [];
  let active = false;
  let lastStarted = 0;
  let pending = Buffer.alloc(0);
  let discarding = false;
  let ended = false;
  let resolver;
  const closeResolver = async () => {
    if (resolver) await resolver.close();
  };
  const emit = value => process.stdout.write(JSON.stringify(value) + '\n');
  const reject = (id, code) => emit({id, ok:false, error:safeError(failure(code))});
  async function pump() {
    if (active) return;
    active = true;
    while (queue.length) {
      const item = queue.shift();
      const wait = MIN_SOURCE_INTERVAL_MS - (Date.now() - lastStarted);
      if (wait > 0) await new Promise(resolve => setTimeout(resolve, wait));
      lastStarted = Date.now();
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(Object.assign(new Error('Timeout'), {name:'TimeoutError'})), item.timeout_ms);
      try {
        resolver ||= createPlaybackResolver(loadModule('./app-source'));
        const options = {quality:item.quality, provider:item.provider, signal:controller.signal, timeout_ms:item.timeout_ms};
        const media = item.video_ids ? await resolver.fetchMany(item.video_ids, options) : await resolver.fetch(item.video_id, options);
        if (controller.signal.aborted) throw Object.assign(failure('ETIMEDOUT'), {
          workerFatal: Boolean(item.video_ids && Object.values(media).some(value => value?.error?.workerFatal === true)),
        });
        if (item.video_ids) {
          const results = Object.fromEntries(item.video_ids.map(video => [video, media[video]?.ok === true ?
            {ok:true,media:media[video].media} : {ok:false,error:safeError(media[video]?.error || failure('INVALID_RESPONSE'))}]));
          emit({id:item.id, ok:true, results});
        } else emit({id:item.id, ok:true, media});
      } catch (error) {
        emit({id:item.id, ok:false, error:safeError(requestFailure(error, controller.signal))});
      } finally {
        clearTimeout(timer);
      }
    }
    active = false;
    if (ended) { process.stdin.pause(); await closeResolver(); }
  }
  function accept(line) {
    if (!line.toString('utf8').trim()) return;
    let value;
    try {
      value = JSON.parse(line.toString('utf8'));
      const item = validateRequest(value);
      if (queue.length >= MAX_QUEUE) return reject(item.id, 'QUEUE_FULL');
      queue.push(item);
      void pump();
    } catch (_) {
      reject(responseId(value), 'INVALID_REQUEST');
    }
  }
  process.stdin.on('data', chunk => {
    let start = 0;
    while (start < chunk.length) {
      const newline = chunk.indexOf(10, start);
      const end = newline < 0 ? chunk.length : newline;
      const part = chunk.subarray(start, end);
      if (!discarding) {
        if (pending.length + part.length > MAX_LINE) {
          pending = Buffer.alloc(0);
          discarding = true;
          reject(null, 'REQUEST_TOO_LARGE');
        } else pending = Buffer.concat([pending, part]);
      }
      if (newline >= 0) {
        if (!discarding) accept(pending);
        pending = Buffer.alloc(0);
        discarding = false;
      }
      start = end + 1;
    }
  });
  process.stdin.on('end', () => {
    ended = true;
    if (pending.length && !discarding) accept(pending);
    pending = Buffer.alloc(0);
    if (!active) void closeResolver();
  });
  process.stdout.on('error', () => { void closeResolver().finally(() => process.exit(0)); });
}

if (require.main === module) startWorker();
module.exports = {transport, checkedEndpoint, validateRequest, safeError, loadModule, startWorker, retryAfterSeconds, createPlaybackResolver, requestFailure};
