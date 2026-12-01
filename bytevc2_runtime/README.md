ByteVC2 helper bundle
====================

The application verifies librempeg.exe against tool-manifest.json before use.
Keep the complete runtime, corresponding source archive and license notices.

Unmodified Windows x64 helper from official hongguo-drama v7.2:
https://github.com/jackotom/hongguo-drama/releases/tag/v7.2
The portable EXE and exact corresponding-source archive were SHA256-verified
against GitHub release metadata. The portable container was extracted only;
its installer/application was never executed.

BVC2/VVC/AAC decoders; libx264, H.264 NVENC and AAC encoders; MOV input;
MP4/null output; only file/pipe protocols (no network). Only standard Windows
DLLs are imported. NVIDIA's existing driver is loaded dynamically, not bundled.
ByteVC2 decoding remains on the CPU, one decoder thread for stability.
The app probes NVENC on 12 frames of real local input before selecting it,
uses CQ18/p4 and retains x264 veryfast/CRF18 as the bounded compatibility fallback.
CQ18 and CRF18 are different encoders' quality scales, not exact equivalence.
Probe success is cached for five minutes; input errors/cancel/timeouts do not
retry CPU. Resolution, frame rate, source audio and publication checks remain.

Verified locally on RTX3050/driver591.86 with cached 1080p ByteVC2 input:
8-second clip: old CPU 19.235s wall/48 CPU-seconds versus NVENC 6.859s wall/
7.062 CPU-seconds, both 240 frames/1920x1080/8.012336s. This short clip is not a
promise about whole-library speed or byte-for-byte quality equivalence.

Capability output is in capability-check.txt; artifact origins and hashes are
in tool-manifest.json and UPSTREAM-SHA256SUMS.txt. RUNTIME-SHA256SUMS.txt covers
the complete local bundle, excluding itself.
