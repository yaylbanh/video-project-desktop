// Persistent private IPC to the self-contained, pinned anonymous SDK helper.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {spawn} = require('node:child_process');
const MAX_LINE = 2 * 1024 * 1024;
const MAX_WAIT = 120000;
function fail(code) { return Object.assign(new Error(code), {code}); }
function record(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }

function verifiedExecutable(root = __dirname) {
  const manifest = JSON.parse(fs.readFileSync(path.join(root, 'source-manifest.json'), 'utf8'));
  const entries = manifest.filter(item => typeof item.file === 'string' && item.file.startsWith('sdk_helper/'));
  if (new Set(entries.map(item => item.file)).size !== entries.length) throw fail('SOURCE_INTEGRITY');
  if (!entries.some(item => item.file === 'sdk_helper/python.exe') ||
      !entries.some(item => item.file === 'sdk_helper/sdk_playback_helper.py')) throw fail('SOURCE_INTEGRITY');
  const base = path.resolve(root, 'sdk_helper');
  const actual = new Set();
  function walk(directory) {
    if (fs.lstatSync(directory).isSymbolicLink()) throw fail('SOURCE_INTEGRITY');
    for (const name of fs.readdirSync(directory)) {
      const target = path.join(directory, name), stat = fs.lstatSync(target);
      if (stat.isSymbolicLink()) throw fail('SOURCE_INTEGRITY');
      if (stat.isDirectory()) walk(target);
      else if (stat.isFile()) actual.add(path.relative(root, target).split(path.sep).join('/'));
      else throw fail('SOURCE_INTEGRITY');
    }
  }
  walk(base);
  if (actual.size !== entries.length || entries.some(item => !actual.has(item.file))) throw fail('SOURCE_INTEGRITY');
  for (const item of entries) {
    const target = path.resolve(root, item.file);
    if (!target.startsWith(base + path.sep) || !/^[a-f0-9]{64}$/.test(item.sha256)) throw fail('SOURCE_INTEGRITY');
    let current = target;
    while (current !== base) {
      if (fs.lstatSync(current).isSymbolicLink()) throw fail('SOURCE_INTEGRITY');
      current = path.dirname(current);
    }
    if (fs.lstatSync(base).isSymbolicLink() || !fs.statSync(target).isFile() ||
        crypto.createHash('sha256').update(fs.readFileSync(target)).digest('hex') !== item.sha256) throw fail('SOURCE_INTEGRITY');
  }
  return path.join(base, 'python.exe');
}

function safeHelperError(value) {
  if (!record(value)) return fail('INVALID_RESPONSE');
  const allowed = new Set(['INVALID_REQUEST','SECURITY_BLOCKED','RESPONSE_TOO_LARGE','EMPTY_RESPONSE',
    'INVALID_RESPONSE','MISSING_MODEL','BUSINESS_REJECTED','HTTP_REJECTED','SERVER_WAIT','TLS_ERROR',
    'ETIMEDOUT','ERR_NETWORK','RUNTIME_MITIGATION_INCOMPATIBLE']);
  const error = fail(allowed.has(value.code) ? value.code : 'INVALID_RESPONSE');
  if (Number.isInteger(value.status) && value.status >= 200 && value.status <= 599) error.status = value.status;
  if (Number.isInteger(value.retry_after) && value.retry_after > 0 && value.retry_after <= 31 * 86400) error.retryAfter = value.retry_after;
  if (value.retry_after_present === true) error.retryAfterPresent = true;
  if (['DNS','CONNECTION','TLS'].includes(value.network_failure)) error.networkFailure = value.network_failure;
  return error;
}

function createSdkPlayback({parseModelResponse, spawnProcess = spawn, executable = verifiedExecutable} = {}) {
  if (typeof parseModelResponse !== 'function') throw fail('INVALID_REQUEST');
  let child = null, pending = null, buffer = Buffer.alloc(0), sequence = 0;
  let closed = false, terminal = null, queue = Promise.resolve();
  let retryUntil = 0, retryError = null;
  function stop(error = fail('ERR_CANCELED')) {
    error.workerFatal = true;
    terminal ||= error;
    const waiting = pending; pending = null;
    waiting?.reject(error);
    if (child) {
      const current = child; child = null;
      current.stdin.end();
      current.kill();
    }
    buffer = Buffer.alloc(0);
  }
  function start() {
    if (child) return;
    if (closed || terminal) throw terminal || fail('ERR_CANCELED');
    let target;
    try { target = executable(); } catch { throw fail('SOURCE_INTEGRITY'); }
    child = spawnProcess(target, ['-I','-B',path.join(path.dirname(target),'sdk_playback_helper.py'),'--serve'], {stdio:['pipe','pipe','ignore'], windowsHide:true});
    child.on('error', () => stop(fail('RUNTIME_ERROR')));
    child.stdin.on('error', () => stop(fail('RUNTIME_ERROR')));
    child.on('exit', () => { if (!closed && !terminal) stop(fail('RUNTIME_ERROR')); });
    child.stdout.on('data', chunk => {
      if (terminal || closed) return;
      let startAt = 0;
      while (startAt < chunk.length) {
        const newline = chunk.indexOf(10, startAt);
        const end = newline < 0 ? chunk.length : newline;
        if (buffer.length + end - startAt > MAX_LINE) return stop(fail('RESPONSE_TOO_LARGE'));
        buffer = Buffer.concat([buffer, chunk.subarray(startAt, end)]);
        if (newline >= 0) {
          let value;
          try { value = JSON.parse(buffer.toString('utf8')); } catch { return stop(fail('INVALID_RESPONSE')); }
          buffer = Buffer.alloc(0);
          if (!pending || !record(value) || value.id !== pending.id || typeof value.ok !== 'boolean') return stop(fail('INVALID_RESPONSE'));
          const waiting = pending; pending = null;
          if (value.ok) waiting.resolve(value);
          else waiting.reject(safeHelperError(value.error));
        }
        startAt = end + 1;
      }
    });
  }
  function exchange(video, timeout, signal) {
    if (signal?.aborted) return Promise.reject(fail('ERR_CANCELED'));
    start();
    return new Promise((resolve, reject) => {
      const id = ++sequence;
      const cancel = () => stop(fail(signal?.reason?.name === 'TimeoutError' ? 'ETIMEDOUT' : 'ERR_CANCELED'));
      const timer = setTimeout(() => stop(fail('ETIMEDOUT')), timeout);
      const finish = fn => value => { clearTimeout(timer); signal?.removeEventListener('abort', cancel); fn(value); };
      pending = {id, resolve:finish(resolve), reject:finish(reject)};
      signal?.addEventListener('abort', cancel, {once:true});
      if (signal?.aborted) return cancel();
      child.stdin.write(JSON.stringify({id, ...(Array.isArray(video) ? {video_ids:video} : {video_id:video}), timeout_ms:timeout}) + '\n');
    });
  }
  async function perform(video, options) {
    if (closed || terminal) throw terminal || fail('ERR_CANCELED');
    if (options.signal?.aborted) throw fail('ERR_CANCELED');
    if (Date.now() < retryUntil) {
      throw Object.assign(fail(retryError.code), retryError, {retryAfter:Math.ceil((retryUntil-Date.now())/1000)});
    }
    const timeout = options.timeout_ms ?? 45000;
    const deadline = Date.now() + timeout;
    try {
      const result = await exchange(video, timeout, options.signal);
      if (result.video_id !== video || !record(result.model) ||
          typeof result.userAgent !== 'string' || !result.userAgent || result.userAgent.length > 1024 || /[\r\n\x00]/.test(result.userAgent)) throw fail('INVALID_RESPONSE');
      const media = await parseModelResponse(result.model, video, options, deadline, options.signal);
      if (!record(media) || media.source !== 'app' || media.vid !== video) throw fail('INVALID_RESPONSE');
      return {...media, userAgent:result.userAgent};
    } catch (error) {
      if (Number.isInteger(error.retryAfter) && error.retryAfter > 0) {
        retryUntil = Date.now() + error.retryAfter * 1000; retryError = error;
      }
      throw error;
    }
  }
  function fetch(video, options = {}) {
    if (typeof video !== 'string' || !/^[1-9][0-9]{7,23}$/.test(video) ||
        !['auto','prefer1080','1080p','720p'].includes(options.quality ?? 'auto') ||
        (options.timeout_ms !== undefined && (!Number.isInteger(options.timeout_ms) || options.timeout_ms < 1000 || options.timeout_ms > MAX_WAIT))) return Promise.reject(fail('INVALID_REQUEST'));
    const task = queue.then(() => perform(video, options));
    queue = task.catch(() => {});
    return task;
  }
  function providerWide(error) {
    return error?.workerFatal === true || error?.retryAfterPresent === true || error?.retryAfter > 0 ||
      [401,403,408,425,429,500,502,503,504].includes(error?.status) ||
      ['BUSINESS_REJECTED','ETIMEDOUT','ERR_CANCELED','ERR_NETWORK','TLS_ERROR'].includes(error?.code);
  }
  async function performMany(videos, options) {
    if (closed || terminal) throw terminal || fail('ERR_CANCELED');
    if (options.signal?.aborted) throw fail('ERR_CANCELED');
    if (Date.now() < retryUntil) throw Object.assign(fail(retryError.code), retryError,
      {retryAfter:Math.ceil((retryUntil-Date.now())/1000)});
    const deadline = Date.now() + (options.timeout_ms ?? 45000), results = {};
    let previousStart = 0;
    const failedRemainder = error => {
      if (Number.isInteger(error.retryAfter) && error.retryAfter > 0) {
        retryUntil = Date.now() + error.retryAfter * 1000; retryError = error;
      }
      for (const video of videos) if (!Object.hasOwn(results, video)) results[video] = {ok:false,error};
      return results;
    };
    // The pinned SDK protocol accepts at most eight IDs. A ten-slot transfer
    // group therefore uses two bounded requests in the same accepted session.
    for (let offset = 0; offset < videos.length; offset += 8) {
      const group = videos.slice(offset, offset + 8);
      try {
        const gap = 1000 - (Date.now() - previousStart);
        if (gap > 0) await new Promise(resolve => setTimeout(resolve, gap));
        if (options.signal?.aborted) throw fail('ERR_CANCELED');
        const remaining = deadline - Date.now();
        if (remaining < 1000) throw fail('ETIMEDOUT');
        previousStart = Date.now();
        const response = await exchange(group, remaining, options.signal);
        if (!record(response.results) || Object.keys(response.results).length !== group.length ||
            group.some(video => !Object.hasOwn(response.results,video))) throw fail('INVALID_RESPONSE');
        for (const video of group) {
          const item = response.results[video];
          try {
            if (!record(item) || typeof item.ok !== 'boolean') throw fail('INVALID_RESPONSE');
            if (!item.ok) throw safeHelperError(item.error);
            if (!record(item.model) || typeof item.userAgent !== 'string' || !item.userAgent ||
                item.userAgent.length > 1024 || /[\r\n\x00]/.test(item.userAgent)) throw fail('INVALID_RESPONSE');
            const media = await parseModelResponse(item.model, video, options, deadline, options.signal);
            if (!record(media) || media.source !== 'app' || media.vid !== video) throw fail('INVALID_RESPONSE');
            results[video] = {ok:true,media:{...media,userAgent:item.userAgent}};
          } catch (error) {
            if (providerWide(error)) return failedRemainder(error);
            results[video] = {ok:false,error};
          }
        }
      } catch (error) {
        // Preserve already validated models, but issue no later request after
        // a failed group (including denial, wait, cancellation or transport).
        return failedRemainder(error);
      }
    }
    return results;
  }
  function fetchMany(videos, options = {}) {
    if (!Array.isArray(videos) || videos.length < 1 || videos.length > 10 || new Set(videos).size !== videos.length ||
        videos.some(video => typeof video !== 'string' || !/^[1-9][0-9]{7,23}$/.test(video)) ||
        !['auto','prefer1080','1080p','720p'].includes(options.quality ?? 'auto') ||
        (options.timeout_ms !== undefined && (!Number.isInteger(options.timeout_ms) || options.timeout_ms < 1000 || options.timeout_ms > MAX_WAIT))) return Promise.reject(fail('INVALID_REQUEST'));
    const task = queue.then(() => performMany(videos.slice(), options));
    queue = task.catch(() => {});
    return task;
  }
  async function close() { closed = true; stop(); await queue; }
  return {fetch, fetchMany, close};
}
module.exports = {createSdkPlayback, safeHelperError, verifiedExecutable};
