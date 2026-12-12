"""Fingerprint only the reviewed SDK integration and its generated local bundle."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "hongguo_runtime"
PREFIXES = ("sdk_helper/", "sdk_vendor/", "sdk_assets/", "sdk_licenses/", "current-source/")
OWNED = {"sdk-playback.cjs", "sdk_playback_helper.py", "worker.cjs", "NOTICE",
         "current-playback.cjs", "playback-signature-v5.js", "signing-v5-current-envelope.json", "app-source.js"}
manifest = ROOT / "source-manifest.json"
records = json.loads(manifest.read_text(encoding="utf-8-sig"))
existing = {record["file"]: record for record in records}
files = []
for name in OWNED:
    path = ROOT / name
    if path.is_file():
        files.append(path)
for prefix in PREFIXES:
    directory = ROOT / prefix
    if directory.is_dir():
        files.extend(path for path in directory.rglob("*") if path.is_file()
                     and "__pycache__" not in path.parts and path.suffix != ".pyc")
current = set()
for path in sorted(files):
    if path.is_symlink() or not path.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError("SDK manifest path must stay inside the reviewed runtime")
    name = path.relative_to(ROOT).as_posix()
    current.add(name)
    data = path.read_bytes()
    record = existing.get(name, {"file": name, "url": "local-reviewed-sdk-integration"})
    record.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
    existing[name] = record
for name in list(existing):
    if name.startswith(PREFIXES) and name not in current:
        del existing[name]
manifest.write_text(json.dumps(list(existing.values()), ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
print(f"Updated {len(current)} SDK runtime fingerprints.")
