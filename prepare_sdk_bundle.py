"""Assemble an offline, isolated SDK runtime from pinned local build inputs."""
from importlib.metadata import distribution
import hashlib
import json
from pathlib import Path
import shutil
import sys
import zipfile

ROOT = Path(__file__).resolve().parent
PYTHON_SHA256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
PYTHON_URL = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
DEPENDENCIES = {"unicorn": "2.1.4", "pycryptodome": "4.6.0", "requests": "2.33.1",
                "certifi": "2026.2.25", "urllib3": "2.6.3", "charset-normalizer": "3.4.7", "idna": "3.11"}


def main():
    deps, archive, target = (Path(value).resolve() for value in sys.argv[1:])
    expected = (ROOT / "build/sdk-helper/portable").resolve()
    if target != expected or target.exists():
        raise ValueError("SDK staging directory must be the empty intended build output")
    sys.path.insert(0, str(deps))
    packages = {name: distribution(name) for name in DEPENDENCIES}
    if any(dist.version != DEPENDENCIES[name] for name, dist in packages.items()):
        raise ValueError("SDK build dependency does not match the verified version")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != PYTHON_SHA256:
        raise ValueError("Official Python archive does not match its published SHA256")
    target.mkdir(parents=True)
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            name = Path(info.filename)
            if name.is_absolute() or ".." in name.parts or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Unsafe Python archive member")
        bundle.extractall(target)
    # CPython's documented embedded search-path configuration, with site disabled.
    (target / "python312._pth").write_text("python312.zip\n.\nsite-packages\n", encoding="ascii")
    site = target / "site-packages"
    for dist in packages.values():
        for item in dist.files or ():
            relative = Path(str(item))
            if relative.is_absolute() or ".." in relative.parts or "__pycache__" in relative.parts or relative.suffix == ".pyc":
                continue
            source = Path(dist.locate_file(item))
            if not source.is_file():
                continue
            destination = site / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    runtime = ROOT / "hongguo_runtime"
    shutil.copy2(runtime / "sdk_playback_helper.py", target / "sdk_playback_helper.py")
    for folder in ("sdk_vendor", "sdk_assets"):
        shutil.copytree(runtime / folder, target / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    provenance = {"python_version": "3.12.10", "python_archive": PYTHON_URL,
                  "python_sha256": PYTHON_SHA256, "dependencies": DEPENDENCIES,
                  "upstream_commit": "f31d87437a77e9b1b3fa8dfd81c9cecee52296eb",
                  "mitigation_changes": False, "runtime_network_install": False}
    (target / "PROVENANCE.json").write_text(json.dumps(provenance, indent=2)+"\n", encoding="utf-8")
    print("Prepared pinned CPython 3.12.10 SDK runtime; no runtime installs or mitigation changes.")


if __name__ == "__main__":
    main()
