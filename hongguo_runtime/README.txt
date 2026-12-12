Hongguo playback runtime

2026-12-03: normal playback uses current-playback.cjs, the current single-model
protocol and opt-in current envelope ported from hongguoTV b993185f39c53ea99147f11b066e4ef3a7387ce1.
Pinned corresponding source and license are in current-source. Existing media
validation still enforces exact episode, advertised resolution and playable MP4.
The worker's explicit provider="sdk" is reserved for SDK update probes; it cannot
silently qualify an SDK update via the current provider. Earlier route descriptions
below document the retained integrations, not the default provider.

Vendored source: https://github.com/jackotom/hongguo-drama
Retrieved 2026-11-10 from main. Exact per-file source URL and SHA-256 are
recorded in source-manifest.json. Local app-source.js changes are documented
in NOTICE; original and patched hashes of modified modules are recorded.
LICENSE is included. worker.cjs is our local
JSON-lines adapter, licensed GPL-3.0-only. The playback-only signature module
is pinned to upstream revision b364419c2b81da3a7e28fd637011aaff9b8acf2c (6.9).
It replaces the old timestamp placeholders with the upstream playback signer.
No npm dependencies are required.

Start with Node.js 22 or later:
  node worker.cjs

One request per line:
  {"id":"request-1","video_id":"7704985128988068888","quality":"prefer1080"}
quality can be auto, prefer1080, 720p or 1080p. Optional timeout_ms is 1000..90000,
default 45000. Episode IDs must be strings, to preserve 64-bit precision.
The desktop downloader requests prefer1080: confirmed1080 is preferred, otherwise
the highest confirmed native resolution is selected from the same model. The
actual dimensions determine the quality label and are checked after decoding.
No upscaling is performed. Explicit1080p remains strict; auto/720p remain supported.

Auto selects the highest available supported resolution before codec preference.
Within that tier, H.264 and HEVC precede ByteVC2 to avoid unnecessary conversion.
Lower tiers are not silently substituted if the highest tier fails validation.
When dimensions are known, auto quality is the shorter side in pixels (for
example 1080p), and width/height are returned for every supported codec.
Without dimensions, an auto source label remains an unconfirmed hint; it cannot
satisfy an explicit 720p/1080p request or an advertised-fallback resolution floor.
An explicit 1080p request requires a known short edge of exactly 1080 pixels.
Neither 720p, a higher tier such as 2160p, nor an unknown-dimension label is
accepted for that batch. allowLowerQuality cannot relax a 1080p request.

Response:
  {"id":"request-1","ok":true,"media":{...}}
or
  {"id":"request-1","ok":false,"error":{"code":"...","message":"..."}}

media contains a temporary URL, codec, source, userAgent, quality, contentKey
(hex or null), and alternative variants. Treat the response as private
runtime data: do not display or retain keys/temporary URLs in ordinary logs.
The metadata alone does not establish that media transferred or decoded.

Installed SDK route added 2026-11-20:
When the verified HG 2.2.8 HGM runtime exists under
%LOCALAPPDATA%/HongguoDownloader/runtime/hgm-73532-af3fd4b62775186a,
the worker uses its unchanged JAR/SO/JRE in a separately owned hidden process.
This route registers its own anonymous com.kylin.read/73532 (aid8704) identity,
reuses one native signer, and resolves content type1004 through the HGM endpoint.
It does not read HG account sessions or device profiles, or change HG settings.
HG binaries are not redistributed here; this route requires that installed
runtime. The existing route below remains available when that runtime is absent.
Native failures do not trigger an extra route or identity change. Both routes
use the same exact-model media/quality/encryption validation. Current live checks
cover the two animation series in the recovery, not all Hongguo content types.

This process keeps module state in memory and handles one request at a time,
with at least 1000 ms between request starts. Episodes share one successfully
registered anonymous playback identity in process memory. Without the installed
SDK, they use the current
video_tab route. Initial failed/cancelled registration can retry under the existing
failure guard. Accepted identities have no forced expiry and are never replaced
because a playback request failed. Session longevity depends on the provider;
no indefinite availability is promised. Registration numeric IDs preserve their
original precision. Only an HTTP 200 empty initial video_tab response without
Retry-After permits one documented Android v5 mobile POST after a cancellable one-second
gap, using the same identity and the remaining original 12-second model budget.
Denials, rate limits and invalid metadata do not enable that fallback. Failed
requests never rotate identity. It does not use a user's
account, browser cookies, installed Android app, or profile files. Provider
Retry-After cooldowns remain enforced, independently of successful-request
pacing. Source availability, registration and episode limits can change.
Failures must stay failures; never label a preview as a full film.

The upstream JavaScript VM confines requires to the eight reviewed modules plus crypto/zlib,
checks source hashes before loading, and provides a limited HTTPS transport
to fqnovel.com/snssdk.com and their subdomains. Redirects are not automatic.
HTTP bodies are limited to 2 MiB while streaming, input lines to 8 KiB, and
the waiting queue to 16 requests. stdout is only the JSON protocol; no media,
cookies, account information, local files or secrets are logged by the worker.
The three local native-adapter files are separately fingerprinted before loading
in the Node host; filesystem/process access is not added to the upstream VM.

Android v5 fallback added2026-11-16 from N3urda/hongguoTV 52f8045e0f65d3bfde4b035352ca7b32b8154f02. The original currentGET remains first. Empty200 may use the v5 player endpoint once; exact requested models from nested1004 or flat maps pass the same media parser. See NOTICE and source-manifest.json for source attribution.

Current primary playback (2026-11-25): the separately owned sdk_helper process
performs anonymous SDK session initialization and keeps that identity in memory.
Its executable, bundled dependencies and data are fingerprinted before launch.
Closing the owning process closes the helper's input pipe and immediately stops
blocked HTTP/SDK work. Per-request cold/warm budgets are 120/45 seconds.
The helper uses signed official CPython 3.12.10 with its default mitigations,
an isolated local module path, and no user Python installation or runtime pip.
The earlier native/JavaScript adapters remain as attributed historical source;
an SDK denial does not automatically switch playback routes.
Use build_sdk_playback.ps1 to prepare/verify the portable helper from the pinned
local build inputs. Its offline test signs a synthetic fixture without network.
See sdk_helper/PROVENANCE.json and NOTICE for versions, source hashes and licenses.
