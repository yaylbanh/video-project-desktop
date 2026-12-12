// SPDX-License-Identifier: GPL-3.0-only
// JavaScript port of N3urda/hongguoTV 52f8045e0f65d3bfde4b035352ca7b32b8154f02:
// Signer.kt, AesV3.kt and V5Constants.kt. See NOTICE and source-manifest.json.
// Wire-format constants are public application protocol data, not account credentials.
'use strict';
const crypto = require('node:crypto');
const sm3 = require('./sm3');
const PROCESS_NONCE = crypto.randomBytes(18).toString('base64url');
const PROCESS_STARTED = Date.now();
const MAGIC = Buffer.from('2d4b4fca49750d433fb5ae2c226dcc56', 'hex');
const LICENSE = '646637794';
const SIGN_KEY = Buffer.from('b23c2a470a20d105dc3f8c4438f8272ed46d6c89ffdcdedd5108698d26e9489d', 'hex');
const SBOX = Buffer.from('53290fe9e51f316f90f74a7e034d367784ab49237cd0135cdc632c322fd3be0e2624a417ecd9151a7ff64f60730a87f9445ec6ada2f865d22b696c4188f24c0df37b75510b939f6bc2fe6883e68bc8c722181ba0bdb08c9871b50c9a16b46eea8eed20ba4b8a14e0fcf1468dbbef05a93e5a9d7dcf06898635c1fd99f5de287a80c594daaab19b6279fbd75070cb52eb2555c456e39e7839853874e2f0013ac0b64742d8ca10e4b79c955de8b843ce4ed464a6a72ed508091c92e7b3eedd1e1dd12afac321618fa3d65f9167c982f43d66a53c6a1997585b346dbf9672ff37cdbc073b2dae11453304df00815476b2a13fccdb30b957a8acafe127400248591238922563e36406d37a24100b7902a028044e218453c2a399199c9d13dc40c55ba67e502273850ebdc1a2e2188b8f2d9e3cb909b8c46a2a9f4a6dd93007eafa65b7b3a881aa908cc74f0ad76bbbb58617c37012ca05a469fd44e62eecf1e4272ce860c0ae5eadf99b20d8f0234174006f3f110d7657d01645d4eff8f71471cbfe1cb2f52648727bf3c9de55153e031b4d61757db63dbf7782eeafe9018a8891362fb14759ac32bab03b349aeb5a377c5156be4c8dfbe13a684bda39cf836697c894545fe0f2491acea9fc6252f4ff1e0fe72bd2df6e67a7f635e5bcc6d1a5dd951d89960887a18eb40c785cdb1f80ed42299333ab98cdd67f316cd54346585dccd759fb722789b08807cc0fda293f7e5e1819bb0353517020b31d3d00374952bea2c421e862040a9ec892a05b266b7a0d0cc316f483b81af39715657ffe32ad8de0c13077646035236ee5363e5f900e9a7cf850a81cd9960b6df73317226f99eaa6fff15cec34acb98246639b918ab2851466a7cdfc4ad1b52c2ae95a58d3734e47ddd5b7560193f644ef9c408b7dee39b4d6aabf4de761e3252d4c7ba3843187745d55e6a5db05d42b45caed43c0c5d0b64bfa9d94a4a9d8f2f0e1a108dcfd288fd2bc1fc7bd675412138169cb09249875ba3b68cfb11180afae104fc9789571c6dfce02413886796ae21e3c488cc21b9f423a066c2eabf98e2fdeeb5776e4f5d09a515ba58cbbab3e37b09fd4f6d9244df80512e84cd7956be301cf64f1429d58577cc241f3a2c655144f81aaf95a4e108da894b38970561ae9002619fbbac91fa922ed202bfc62cb08e0de2a7f3631435f8b47c8a3c563b4db4071ce74c46da6fa696a9e282d1e825d663b93bfd56c48dce1884bb10fccea063929f746443fd830a4232e53da21a1f2d1bdfebc3a02c10a1b8ad31d04fd616590d272ac737e98eb33af60528716bee78ec0ee8699031177277d9cff32542c67caf5f44591681335ae0e178f3409a7803db83892dde5b9b7f0c750e24aef077badd678a09b850b84ec1597e4963cb5e675df1c0d6fb618496ecd76c35c798325590c2fb27a5e', 'hex');
const HASH_TABLE = [3954593711, 128638146, 3476129727, 3759225087, 1829502207, 1513137086, 3021657656, 873991864, 4063488879, 2980414668, 3435335111, 1204935505, 3579204574, 1890078625, 1464286226, 4151247496, 738688778, 3658336976, 4223168364, 4257533696, 1753874957, 3866543782, 2362848139, 440175886, 3437801579, 1792077067, 2689738519, 3698437251, 579197809, 3585400230, 1936688720, 1700802668, 1635574438, 3827515774, 172024131, 1414414386, 2296380202, 1902910176, 1279687304, 95566771, 3788552294, 3131301048, 2922607827, 3275233872, 386070363, 4268598120, 4038381384, 1309670328, 1923797261, 650459709, 4072464630, 3025499521, 1243971549, 2352054946, 2869640070, 1029569300, 1326462516, 3548074711, 1146027798, 3943314385, 1822977902, 2640807, 137919738, 1605596550];
const u32 = n => n >>> 0;
const rol = (n, bits) => u32((n << (bits & 31)) | (n >>> ((32 - bits) & 31)));
const ror = (n, bits) => rol(n, -bits);
const le32 = n => { const b = Buffer.alloc(4); b.writeUInt32LE(u32(n)); return b; };
const be32 = n => { const b = Buffer.alloc(4); b.writeUInt32BE(u32(n)); return b; };
const u64 = n => BigInt.asUintN(64, n);
const ror64 = (n, bits) => { const b = BigInt(bits); return u64((u64(n) >> b) | (u64(n) << (64n - b))); };
const le64 = n => { const b = Buffer.alloc(8); b.writeBigUInt64LE(u64(n)); return b; };
const md5 = bytes => crypto.createHash('md5').update(bytes).digest();
const xor = (a, b) => Buffer.from(a.map((v, i) => v ^ b[i % b.length]));
function fail(code = 'INVALID_REQUEST') { return Object.assign(new Error(code), {code}); }
function rand(options = {}) {
  const n = (options.random || Math.random)();
  if (!Number.isFinite(n) || n < 0 || n >= 1) throw fail();
  return u32(Math.floor(n * 4294967296));
}
function varint(value) {
  let n = BigInt(value);
  if (n < 0n) throw fail();
  const out = [];
  while (n > 127n) { out.push(Number(n & 127n) | 128); n >>= 7n; }
  out.push(Number(n));
  return Buffer.from(out);
}
function proto(fields) {
  return Buffer.concat(fields.map(([tag, value, type]) => {
    if (type === 'float') { const data=Buffer.alloc(4); data.writeFloatLE(value); return Buffer.concat([varint((BigInt(tag)<<3n)|5n),data]); }
    if (type === 'sint') {
      const n = BigInt(value);
      return Buffer.concat([varint(BigInt(tag) << 3n), varint(n < 0n ? -n * 2n - 1n : n * 2n)]);
    }
    const data = Buffer.isBuffer(value) ? value : Buffer.from(String(value), 'utf8');
    return data.length ? Buffer.concat([varint((BigInt(tag) << 3n) | 2n), varint(data.length), data]) : Buffer.alloc(0);
  }));
}
function getIv(initial, data) {
  let value = initial | 0;
  for (let i = 0; i < data.length; i++) {
    value = i & 1 ? ~((value >>> 7) ^ value ^ (data[i] | (value << 12)))
      : (value >>> 4) ^ value ^ (value << 6) ^ data[i];
  }
  return value;
}
function rawBranch(queryDigest, bodyDigest, timestamp) {
  return getIv(getIv(getIv(0x20230928, queryDigest), bodyDigest), le32(timestamp)) & 15;
}
function branchV5(query, body, timestamp) {
  return rawBranch(sm3(Buffer.from(query)), body == null ? Buffer.alloc(16) : md5(body), timestamp) === 12 ? 0 : 1;
}
function sumMd5(data) {
  let check = 0x20220420;
  for (let i = 0; i < 12; i++) {
    const temp = (check >>> (i & 1 ? 5 : 3)) ^ check;
    check = i & 1 ? ~(data[i] | (check << 11)) : data[i] ^ (check << 7);
    check ^= temp;
  }
  return u32((check | 4) ^ 0x1000000);
}
function hashF13V5(queryDigest, bodyDigest, timestamp) {
  if (!Buffer.isBuffer(queryDigest) || queryDigest.length !== 32 || !Buffer.isBuffer(bodyDigest)
      || bodyDigest.length !== 16 || rawBranch(queryDigest, bodyDigest, timestamp) !== 12) throw fail();
  const seed = 0x9d4a97c2;
  const count = u32(seed + timestamp);
  const table = HASH_TABLE.map(n => ror(n, u32(count + 1) & 255));
  const shift = u32(count + 2) & 7;
  const pad = Buffer.from([0xfa, 0x45, 0x61, 0xd7].map(n => ((n | (n << 8)) >> shift) & 255));
  const data = Buffer.concat([queryDigest, bodyDigest, le32(timestamp), pad, Buffer.from('00000000000001a0', 'hex')]);
  const di = [];
  for (let i = 0; i < data.length; i += 4) di.push(data.readUInt32BE(i));
  for (let i = 0; i < 112; i++) {
    const x = di[i + 1], y = di[i + 14];
    di.push(u32(di[i] + di[i + 9] + u32(rol(x, 14) ^ rol(x, 25) ^ (x >>> 3))
      + u32(rol(y, 13) ^ rol(y, 15) ^ (y >>> 10))));
  }
  const initial = [0x7aba4fc8, 0x67166507, 0x6403fa00, 0x340f512f, 984304912, 3005047866, 2874125293, 2152413264]
    .map(n => ror(n, count));
  const d = initial.slice();
  const chosen = [96, 1, 3, 4, 0, 6, 5, 2, 0, 7, 7];
  for (let i = 0; i < chosen[0]; i++) {
    const base = u32(seed + i);
    const n1 = u32(((d[chosen[3]] ^ d[chosen[4]]) & d[chosen[1]]) ^ d[chosen[3]]);
    const n2 = u32(rol(d[chosen[1]], 26) ^ rol(d[chosen[1]], 21) ^ rol(d[chosen[1]], 7));
    const n4 = u32(di[base & 127] + n1 + n2 + table[base & 63] + d[chosen[5]]);
    const n5 = u32(rol(d[chosen[2]], 30) ^ rol(d[chosen[2]], 19) ^ rol(d[chosen[2]], 10));
    const n6 = u32((d[chosen[2]] & d[chosen[6]]) | ((d[chosen[2]] | d[chosen[6]]) & d[chosen[7]]));
    const old = d[chosen[9]];
    d.unshift(d.pop());
    d[chosen[10]] = u32(n5 + n6 + n4);
    d[chosen[8]] = u32(old + n4);
  }
  const ret = Buffer.concat(d.map((n, i) => be32(u32(n + initial[i]))));
  const folded = xor(ret.subarray(0, 16), ret.subarray(16, 32));
  return Buffer.concat([folded, le32(sumMd5(folded) | 0x20)]);
}
function encryptCarrierV5(source, key, iv, timestamp) {
  if (!Buffer.isBuffer(source) || source.length < 248 || !Buffer.isBuffer(key) || key.length !== 16
      || !Buffer.isBuffer(iv) || iv.length !== 16) throw fail();
  const word = timestamp & 3;
  const box = SBOX.subarray(word * 256, (word + 1) * 256);
  const con = [[2,0,3,1],[1,3,2,0],[3,2,1,0],[2,3,1,0]][word];
  const order = [[0,9,14,15,4,13,2,7,8,1,6,3,12,5,10,11], [0,9,14,11,4,13,2,3,8,1,6,15,12,5,10,7],
    [0,9,14,3,4,13,2,15,8,1,6,11,12,5,10,7], [0,9,14,15,4,13,2,3,8,1,6,11,12,5,10,7]][word];
  const initial = [0xbbb5de72,0xd4638d5b,0x92a5f73b,0x89f8a1c9][word];
  const expanded = Array.from(Buffer.concat([xor(Buffer.concat(Array.from({length:4}, () => le32(initial))), key), Buffer.alloc(32)]));
  let rounds = 8;
  for (let i = 4; i < 12; i++) {
    const at = 4 * (i - 1);
    let [a,b,c,d] = expanded.slice(at, at + 4);
    if ((i & 3) === 0) {
      const t = ((initial >> (rounds & 24)) ^ box[b]) & 255;
      b = box[c]; c = box[d]; d = box[a]; a = t;
    }
    rounds += 2;
    expanded[at + 4] = a ^ expanded[at - 12]; expanded[at + 5] = b ^ expanded[at - 11];
    expanded[at + 6] = c ^ expanded[at - 10]; expanded[at + 7] = d ^ expanded[at - 9];
  }
  const keys = Array.from({length:12}, (_, i) => expanded.slice(i * 4, i * 4 + 4));
  function block(value) {
    let rows = Array.from({length:4}, (_, i) => Array.from(value.subarray(i * 4, i * 4 + 4)));
    const addCon = offset => { for (let i=0;i<4;i++) for(let j=0;j<4;j++) rows[i][j] ^= keys[offset+i][con[j]]; };
    addCon(0);
    for (let round = 1; round <= 2; round++) {
      rows = rows.map(row => row.map(n => box[n]));
      const before = rows.map(row => row.slice());
      rows = con.map(i => before[i].slice());
      const flat = rows.flat();
      rows = Array.from({length:4}, (_, i) => Array.from({length:4}, (_, j) => flat[order[i*4+j]]));
      if (round === 1) {
        rows = rows.map(row => con.map(i => row[i]));
        const xt = n => ((n << 1) ^ (n & 128 ? 0x1b : 0)) & 255;
        for(let i=0;i<4;i++) {
          const t=rows[0][i]^rows[1][i]^rows[2][i]^rows[3][i], u=rows[0][i];
          rows[0][i]^=t^xt(rows[0][i]^rows[1][i]); rows[1][i]^=t^xt(rows[1][i]^rows[2][i]);
          rows[2][i]^=t^xt(rows[2][i]^rows[3][i]); rows[3][i]^=t^xt(rows[3][i]^u);
        }
      }
      addCon(round * 4);
    }
    for(let i=0;i<4;i++) for(let j=0;j<4;j++) rows[i][j] ^= keys[4+i][j];
    return Buffer.from(rows.flat());
  }
  const wire=[6,5,3,4,2,7,1,0], compact=[1,7,3,6,2,0,4,5], plaintext=Buffer.alloc(32);
  for(let i=0;i<31;i++) for(let j=0;j<8;j++) plaintext[i] |= ((source[i*8+j] >>> wire[j]) & 1) << compact[j];
  plaintext[31]=1;
  const first=block(xor(plaintext.subarray(0,16),iv));
  const carrierKey=Buffer.concat([first,block(xor(plaintext.subarray(16,32),first))]);
  const out=Buffer.from(source);
  for(let i=0;i<31;i++) for(let j=0;j<8;j++) {
    const at=i*8+j;
    out[at]=(out[at]&~(1<<wire[j]))|(((carrierKey[i]>>>compact[j])&1)<<wire[j]);
  }
  return Buffer.concat([carrierKey.subarray(31),out]);
}
function xmxor(data, key) {
  const encoded=Buffer.alloc(data.length);
  for(let i=0;i<data.length;i++) {
    const at=(i*4)&28, d0=key[at], d1=key[at+1], v=data[i];
    let d2=(((v<<4)|(v>>>4))&255)+d0;
    d2=(~d2)^d1; d2=(((d2&255)<<3)|((d2&255)>>>5))&255;
    d2=(d2+d1)&255; d2=(d2^d0)&255; encoded[data.length-i-1]=~d2;
  }
  const last=encoded[encoded.length-1]^encoded[encoded.length-2], first=encoded[0];
  encoded[0]=~last+first; encoded[1]=(encoded[0]^encoded[encoded.length-1]^254)+encoded[1];
  encoded[2]+=((last-first)^(((encoded[1]<<3)|(encoded[1]>>>5))&255)^2);
  for(let i=0;i<encoded.length-4;i++) encoded[i+3]=~((((encoded[i+2]<<3)|(encoded[i+2]>>>5))&255)^encoded[i+1]^(i+3))+encoded[i+3];
  encoded[encoded.length-1]^=encoded[encoded.length-2];
  let sum=0; for(let i=1;i<encoded.length;i++) sum+=encoded[i];
  encoded[0]=(encoded[0]^encoded[1])+sum;
  return encoded;
}
function medusaV5(url, body, timestamp, identity, options = {}) {
  if (options.currentAppProtocol === true) return medusaCurrentV5(url, body, timestamp, identity, options);
  const query=sm3(Buffer.from(url.substring(url.indexOf('?')+1))), f13=hashF13V5(query, body==null?Buffer.alloc(16):md5(body), timestamp);
  const flags=Buffer.alloc(8), version=identity.version_name;
  const nonceText=options.processNonce ?? PROCESS_NONCE, processStarted=options.processStarted ?? PROCESS_STARTED;
  const deviceInfo=proto([[1,1,'sint'],[2,2,'sint'],[3,'8662'],[4,identity.device_id],[5,nonceText],
    [6,'!noperm!'],[12,'Asia/Shanghai,8'],[13,'zh_CN'],[22,identity.os_version],[25,processStarted,'sint'],
    [30,identity.device_type],[31,'HONOR'],[32,identity.device_type],[34,'HONOR']]);
  const env=proto([[6,'v04.10.03.04-bugfix'],[8,identity.channel],[12,deviceInfo],[14,version]]);
  const message=proto([[1,MAGIC],[2,5,'sint'],[3,rand(options),'sint'],[4,'8662'],[5,identity.device_id],[6,LICENSE],
    [7,version],[8,'v04.10.03-ml-android'],[9,0x040a0300,'sint'],[10,flags],[12,timestamp,'sint'],[13,f13],
    [14,query.subarray(0,6)],[15,proto([[1,1,'sint'],[2,1,'sint'],[3,1,'sint'],[5,1,'sint']])],
    [17,timestamp,'sint'],[20,'none'],[21,377,'sint'],[23,env],
    [24,'{"cmr":16777216,"cmr2":16777216,"un_h":11,"vpn":0,"kd":0,"dyn":"","do":1,"tk":true}']]);
  const nonce=rand(options), hash=sm3(Buffer.concat([SIGN_KEY,le32(nonce),SIGN_KEY])), high=(nonce>>>16)&255;
  const seed=le32(~(((high<<11)|(nonce>>>24))^(high>>>5)^high));
  const transformed=Buffer.concat([flags,xmxor(message,hash)]).reverse();
  for(let i=0;i<transformed.length;i++) transformed[i]^=seed[(~i)&3];
  const check=0x18000001|((query[0]&63)<<14)|((f13[0]&63)<<8);
  const packed=Buffer.concat([Buffer.from([0xca]),le32(rand(options)),le32(check),transformed,Buffer.from([nonce>>>16,nonce>>>24])]);
  const encrypted=encryptCarrierV5(packed,md5(SIGN_KEY.subarray(0,16)),md5(SIGN_KEY.subarray(16,32)),timestamp);
  const prefix=xor(Buffer.concat([le32(5),MAGIC]),le32(timestamp));
  return Buffer.concat([prefix,Buffer.from([nonce,nonce>>>8,0,1]),encrypted]).toString('base64');
}
// Current 74732 envelope ported from N3urda/hongguoTV b993185f39c53ea99147f11b066e4ef3a7387ce1.
// Opt in explicitly; the earlier protocol and its fixtures remain unchanged.
function medusaCurrentV5(url, body, timestamp, identity, options = {}) {
  const query=sm3(Buffer.from(url.substring(url.indexOf('?')+1))), f13=hashF13V5(query, body==null?Buffer.alloc(16):md5(body), timestamp);
  const flags=Buffer.alloc(8), version=identity.version_name;
  const nonceText=options.processNonce ?? PROCESS_NONCE, processStarted=options.processStarted ?? PROCESS_STARTED;
  const deviceToken=nonceText.length===25&&nonceText.startsWith('A')?nonceText:'A'+(nonceText+'AAAAAAAAAAAAAAAAAAAAAAAA').slice(0,24);
  const brand=identity.device_brand||'HONOR',type=identity.device_type;
  const random=options.random||Math.random;
  const envLaunch=Math.floor(random()*21)+100,envPid=Math.floor(random()*2000)+10001;
  const deviceInfo=proto([[1,1,'sint'],[2,2,'sint'],[3,'8662'],[4,identity.device_id],[5,deviceToken],
    [6,'!noperm!'],[7,-888888,'sint'],[8,-888888,'sint'],[9,3,'sint'],[10,-888888,'sint'],
    [11,'!notset!'],[12,'Asia/Shanghai,8'],[13,'zh_CN'],[14,4,'sint'],
    [16,0,'float'],[17,0,'float'],[18,0,'float'],[19,0,'float'],[20,0,'float'],[21,0,'float'],
    [22,identity.os_version],[23,41,'sint'],[24,36,'sint'],[25,processStarted,'sint'],
    [26,processStarted,'sint'],[27,processStarted,'sint'],[28,options.nowMs??Date.now(),'sint'],
    [29,-1,'sint'],[30,type],[31,brand],[32,type],[33,type],[34,brand],[35,brand],[36,brand],[38,31,'sint']]);
  const env=proto([[1,envLaunch,'sint'],[2,247235599,'sint'],[3,247235596,'sint'],[5,7,'sint'],
    [6,'v04.10.03.04-bugfix'],[7,envPid,'sint'],[8,identity.channel],[12,deviceInfo],
    [13,proto([[1,timestamp,'sint'],[2,-2,'sint'],[4,200,'sint']])],[14,version]]);
  const message=proto([[1,MAGIC],[2,5,'sint'],[3,rand(options),'sint'],[4,'8662'],[5,identity.device_id],[6,LICENSE],
    [7,version],[8,'v04.10.03-ml-android'],[9,0x040a0300,'sint'],[10,flags],[12,timestamp,'sint'],[13,f13],
    [14,query.subarray(0,6)],[15,proto([[1,305,'sint'],[2,4,'sint'],[3,694367,'sint'],[5,1621072674,'sint']])],
    [16,deviceToken],[17,timestamp,'sint'],[20,'none'],[21,369,'sint'],[23,env],
    [24,'{"cmr":16777216,"cmr2":16777216,"un_h":11,"vpn":0,"kd":0,"dyn":"","do":1,"tk":true}']]);
  const nonce=rand(options), hash=sm3(Buffer.concat([SIGN_KEY,le32(nonce),SIGN_KEY])), high=(nonce>>>16)&255;
  const seed=le32(~(((high<<11)|(nonce>>>24))^(high>>>5)^high));
  const transformed=Buffer.concat([flags,xmxor(message,hash)]).reverse();
  for(let i=0;i<transformed.length;i++) transformed[i]^=seed[(~i)&3];
  const check=0x18000001|((query[0]&63)<<14)|((f13[0]&63)<<8);
  const packed=Buffer.concat([Buffer.from([0xca]),le32(rand(options)),le32(check),transformed,Buffer.from([nonce>>>16,nonce>>>24])]);
  const encrypted=encryptCarrierV5(packed,md5(SIGN_KEY.subarray(0,16)),md5(SIGN_KEY.subarray(16,32)),timestamp);
  const prefix=xor(Buffer.concat([le32(5),MAGIC]),le32(timestamp));
  return Buffer.concat([prefix,Buffer.from([nonce,nonce>>>8,0,1]),encrypted]).toString('base64');
}
function heliosV5(timestamp, options = {}) {
  const random=rand(options), ascii=Buffer.from(md5(Buffer.concat([le32(random),Buffer.from('8662')])).toString('hex'));
  const words=Array.from({length:4},(_,i)=>ascii.readBigUInt64LE(i*8));
  const table=[words[0]];
  let b0=words.shift(), b8=words.shift();
  for(let i=0;i<34;i++) {
    let x8=u64(ror64(b8,8)+b0)^BigInt(i); words.push(x8);
    x8=u64(x8^ror64(b0,61)); table.push(x8); b0=x8; b8=words.shift();
  }
  const text=Buffer.from(`${timestamp}-${LICENSE}-8662`), padding=16-text.length%16;
  const data=Buffer.concat([text,Buffer.alloc(padding,padding)]), out=[le32(random)];
  for(let at=0;at<data.length;at+=16) {
    let a=data.readBigUInt64LE(at),b=data.readBigUInt64LE(at+8);
    for(let i=0;i<34;i++) { b=u64(table[i]^u64(a+ror64(b,8))); a=u64(b^ror64(a,61)); }
    out.push(le64(a),le64(b));
  }
  return Buffer.concat(out).toString('base64');
}
// Java URLEncoder leaves '*' unchanged; spaces are then normalized to %20.
const encodePart = value => encodeURIComponent(value).replace(/[!'()]/g,c=>`%${c.charCodeAt(0).toString(16).toUpperCase()}`);
const encodeQuery = values => Object.entries(values).map(([k,v])=>`${encodePart(k)}=${encodePart(v)}`).join('&');
function signPlaybackV5(baseUrl, values, body, nowMs = Date.now(), options = {}) {
  if (typeof baseUrl !== 'string' || !baseUrl.startsWith('https://') || baseUrl.includes('?') || baseUrl.includes('#')
      || !values || typeof values !== 'object' || Array.isArray(values) || !Buffer.isBuffer(body)
      || !Number.isSafeInteger(nowMs) || nowMs < 0 || nowMs > 2147483647000) throw fail();
  if (Object.values(values).some(v=>typeof v!=='string')) throw fail();
  for(const key of ['device_id','iid','version_name','os_version','device_type','channel']) if (!values[key]) throw fail();
  const timestamp=Math.floor(nowMs/1000);
  for(let offset=0;offset<1024;offset++) {
    const query=encodeQuery({...values,_rticket:String(nowMs+offset)});
    if(branchV5(query,body,timestamp)!==0) continue;
    const url=`${baseUrl}?${query}`;
    return {url,headers:{'x-khronos':String(timestamp),'x-helios':heliosV5(timestamp,options),
      'x-medusa':medusaV5(url,body,timestamp,values,options),'Content-Type':'application/json; charset=utf-8',
      'x-ss-stub':md5(body).toString('hex').toUpperCase()},body};
  }
  throw fail('SIGNING_FAILED');
}
module.exports={signPlaybackV5,hashF13V5,encryptCarrierV5,medusaV5,heliosV5,branchV5,encodeQuery};
