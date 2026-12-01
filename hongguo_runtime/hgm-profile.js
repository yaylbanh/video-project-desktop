// SPDX-License-Identifier: GPL-3.0-only
// HGM 7.3.5.32 anonymous profile. No network or HG account/config access.
// Fields recovered from installed HG v2.2.8 PE functions 0x1406891d0,
// 0x140680820, 0x14069cff0. Live exact-episode metadata validated 2026-11-20.
// ttEncrypt is adapted from playback-device.js (GPL-3.0-only), originally
// tsukiyo-zero/hongguoTV commit 388931852ddc614db8b00775a3dc54c5ede6307f.
'use strict';
const crypto = require('node:crypto');
const { gzipSync } = require('node:zlib');
const os = require('node:os');

const HGM_UA = 'com.kylin.read/73532 (Linux; U; Android 10; zh_CN_#Hans; EML-AL00; Build/HUAWEIEML-AL00; Cronet/TTNetVersion:8d40f833 2026-03-03 QuicVersion:21ac1950 2025-11-18)';
const ROM = 'EmotionUI_10.0.0_EML-AL00 10.0.0.176(C00E175R1P4)';
const KDF_SALT = Buffer.from('4dd4c2e6b83162090e52b3c7a6733ba41cb2462b829ab58a196b39db57177524f49baf7f08e8d68d26a72e37c1a95a2f1f05a51892aef2949732b62a38aadd58', 'hex');
const ordered = x => Array.isArray(x) ? x.map(ordered) : x && typeof x === 'object'
  ? Object.fromEntries(Object.keys(x).sort().map(k => [k, ordered(x[k])])) : x;
const compact = x => JSON.stringify(ordered(x));
// HG encoder 0x14069b9a0 in false mode: ASCII alnum - . _ ~ * are literal;
// spaces are %20, and parentheses/apostrophes/exclamation marks are escaped.
const percentEncode = x => encodeURIComponent(String(x)).replace(/[!'()]/g,c=>'%'+c.charCodeAt(0).toString(16).toUpperCase());
const queryString = q => Object.keys(q).sort().map(k => percentEncode(k) + '=' + percentEncode(q[k])).join('&');
const md5 = data => crypto.createHash('md5').update(data).digest('hex').toUpperCase();

function makeSeed(now = Date.now()) {
  return { cdid: crypto.randomUUID(), clientudid: crypto.randomUUID(),
    openudid: crypto.randomUUID().slice(0, 8) + crypto.randomUUID().slice(0, 8),
    apk_first_install_time: now };
}
function buildHgmQuery(profile, now = Date.now()) {
  const q = { aid:'8704',app_name:'kylin_read',version_code:'73532',version_name:'7.3.5.32',
    manifest_version_code:'73532',update_version_code:'73532',ac:'wifi',channel:'huawei_8704_64',
    device_platform:'android',os:'android',ssmix:'a',device_type:'EML-AL00',device_brand:'HUAWEI',
    language:'zh',os_api:'29',os_version:'10',resolution:'1080*2159',dpi:'480',host_abi:'arm64-v8a',
    dragon_device_type:'phone',pv_player:'73532',compliance_status:'0',need_personal_recommend:'1',
    player_so_load:'1',is_android_pad_screen:'0',rom_version:ROM,_rticket:String(now) };
  for (const k of ['device_id','iid','cdid','openudid','oaid','klink_edi','klink_eii'])
    if (profile[k] !== undefined && profile[k] !== '') q[k] = String(profile[k]);
  const egdi = profile.klink_egdi || profile.egdi;
  if (egdi) q.klink_egdi = String(egdi);
  for (const k of ['normal_session_id','cold_start_session_id','session_uuid']) q[k] = crypto.randomUUID();
  return q;
}
function buildHgmPlayback(profile, episodeIds, {now=Date.now(),contentType=1004,readingRequest}={}) {
  if (!Array.isArray(episodeIds) || !episodeIds.length || episodeIds.length>15 ||
      new Set(episodeIds).size !== episodeIds.length || episodeIds.some(x=>typeof x!=='string'||!/^\d{1,24}$/.test(x)||!/[1-9]/.test(x)))
    throw new Error('Invalid exact episode list');
  if (![1,1001,1004].includes(contentType)) throw new Error('Unsupported content type');
  if (!/^\d{1,30}$/.test(profile.device_id||'') || !/^\d{1,30}$/.test(profile.iid||'')) throw new Error('Registered HGM identity required');
  const document = {mixed_video_id_map:{[String(contentType)]:episodeIds},biz_param:{
    detail_page_version:0,device_level:2,need_all_video_definition:true,need_mp4_align:false,use_os_player:false,video_platform:1024}};
  const data = gzipSync(Buffer.from(compact(document)));
  const stub = md5(data);
  const q = buildHgmQuery(profile,now);
  const headers = {'User-Agent':HGM_UA,Accept:'application/json; charset=utf-8,application/x-protobuf',
    'Accept-Encoding':'gzip, deflate','Content-Type':'application/json; charset=utf-8','Content-Encoding':'gzip',
    'X-SS-DP':'8704','X-SS-STUB':stub,'x-vc-bdturing-sdk-version':'4.0.3.cn','sdk-version':'2',
    'passport-sdk-version':'5051451','x-ttnet-bypass-to':'-1'};
  // PE call imports GetTickCount64; suffix = uptime_ms % 2e9 + 1e8.
  headers['x-reading-request']=readingRequest || `${now}-${Math.trunc(os.uptime()*1000)%2000000000+100000000}`;
  return {method:'POST',url:'https://api5-normal-sinfonlinea.fqnovel.com/novel/player/multi_video_model/v1/?'+queryString(q),
    headers,data,stub,document,query:q};
}
function buildHgmRegistrationDocument(seed=makeSeed(),now=Date.now()) {
  const header = {aid:8704,app_name:'kylin_read',package:'com.kylin.read',display_name:'红果漫剧',
    app_version:'7.3.5.32',app_version_minor:'7.3.5.32',version_code:73532,manifest_version_code:73532,
    update_version_code:73532,channel:'huawei_8704_64',device_platform:'android',os:'Android',os_api:29,
    os_version:'10',device_model:'EML-AL00',device_brand:'HUAWEI',device_manufacturer:'HUAWEI',language:'zh',
    resolution:'2159x1080',density_dpi:480,display_density:'mdpi',rom:'EMUI-EmotionUI_10.0.0-10.0.0.176C00',
    rom_version:ROM,cpu_abi:'arm64-v8a',region:'CN',timezone:8,tz_name:'Asia/Shanghai',tz_offset:28800,
    access:'wifi',openudid:seed.openudid,clientudid:seed.clientudid,cdid:seed.cdid,req_id:crypto.randomUUID(),
    git_hash:'6110cd4',sdk_version:'4.3.2-rc.42',sdk_version_code:4030292,sdk_flavor:'cnInner',
    sdk_target_version:30,release_build:'1bb321e',sig_hash:'c59ff388860fc1d43b36bdcc3f76dd61',
    not_request_sender:1,pre_installed_channel:'',tweaked_channel:'huawei_8704_64',
    apk_first_install_time:seed.apk_first_install_time,is_system_app:0,guest_mode:0,sim_serial_number:[],
    custom:{host_bit:64,account_region:'cn',account_region_src:'fallback',dragon_device_type:'phone',is_android_pad_screen:'0'}};
  return {header,magic_tag:'ss_app_log',_gen_time:now};
}
function ttEncryptCompressed(compressed) {
  const random=crypto.randomBytes(32);
  const derived=crypto.createHash('sha512').update(Buffer.concat([
    crypto.createHash('sha512').update(random).digest(),KDF_SALT])).digest();
  const cipher=crypto.createCipheriv('aes-128-cbc',derived.subarray(0,16),derived.subarray(16,32));
  const plaintext=Buffer.concat([crypto.createHash('sha512').update(compressed).digest(),compressed]);
  return Buffer.concat([Buffer.from('746305100000','hex'),random,cipher.update(plaintext),cipher.final()]);
}
function buildHgmRegistration({seed=makeSeed(),now=Date.now()}={}) {
  const document=buildHgmRegistrationDocument(seed,now);
  const data=ttEncryptCompressed(gzipSync(Buffer.from(compact(document))));
  const q={req_id:document.header.req_id,use_store_region_cookie:'1',cronet_version:'8d40f833_2026-03-03',
    ttnet_version:'4.2.243.31-douyin',tt_data:'a'};
  return {method:'POST',url:'https://log5-applog.fqnovel.com/service/2/device_register/?'+queryString(q),
    headers:{'User-Agent':HGM_UA,'Accept-Encoding':'gzip','Content-Type':'application/octet-stream;tt-data=a',
      'X-SS-DP':'8704','X-SS-STUB':md5(data),'log-encode-type':'gzip','X-SS-REQ-TICKET':String(now)},
    data,seed,document,query:q};
}
function parseRegistration(response,seed) {
  function id(name) {
    const x=response?.[name+'_str']??response?.[name];
    if(typeof x==='number') return Number.isSafeInteger(x)&&x>0?String(x):'';
    return typeof x==='string'&&/^\d{1,30}$/.test(x)&&/[1-9]/.test(x)?x:'';
  }
  const device_id=id('device_id'),iid=id('install_id');
  for(const key of ['code','Code','status_code'])if(Object.hasOwn(response||{},key)){
    const value=response[key];
    if(!['number','string'].includes(typeof value)||!/^[-]?\d+$/.test(String(value))||!Number.isSafeInteger(Number(value)))
      throw Object.assign(new Error('INVALID_RESPONSE'),{code:'INVALID_RESPONSE'});
    if(Number(value)!==0)throw Object.assign(new Error('BUSINESS_REJECTED'),{code:'BUSINESS_REJECTED'});
  }
  if(!device_id||!iid)throw Object.assign(new Error('INVALID_RESPONSE'),{code:'INVALID_RESPONSE'});
  return {...seed,device_id,iid,channel:'huawei_8704_64',aid:'8704'};
}
module.exports={HGM_UA,buildHgmQuery,buildHgmPlayback,makeSeed,buildHgmRegistrationDocument,buildHgmRegistration,parseRegistration,compact};
