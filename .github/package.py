"""Build a reproducible plugin ZIP from tracked Git objects only."""

import ast
import hashlib
import io
import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml

root = Path(__file__).resolve().parents[1]
destination = Path(sys.argv[1])
destination.mkdir(exist_ok=True, parents=True)
ref = sys.argv[2] if len(sys.argv) > 2 else "HEAD"
tree = subprocess.check_output(["git", "ls-tree", "-rz", ref], cwd=root)
blobs = {}
for entry in tree.split(b"\0"):
    if not entry:
        continue
    meta, raw_path = entry.split(b"\t", 1)
    mode, kind, sha = meta.split()
    name = raw_path.decode()
    path = PurePosixPath(name)
    if path.parts[0] in {"tests", ".github", ".gitignore", ".gitattributes"}:
        continue
    if (
        mode not in (b"100644", b"100755")
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or ":" in name
        or path.suffix in {".pyc", ".zip", ".log", ".env"}
        or "__pycache__" in path.parts
    ):
        raise ValueError(f"Unexpected archive member: {name}")
    blobs[name] = sha

# Use a single Git process so even large asset trees are cheap to archive on Windows.
stream = io.BytesIO(
    subprocess.check_output(
        ["git", "cat-file", "--batch"],
        cwd=root,
        input=b"".join(sha + b"\n" for sha in blobs.values()),
    )
)
files = {}
for name, expected in blobs.items():
    sha, kind, length = stream.readline().split()
    if sha != expected or kind != b"blob":
        raise ValueError(f"Unexpected object: {name}")
    files[name] = stream.read(int(length))
    if stream.read(1) != b"\n":
        raise ValueError(f"Truncated object: {name}")
    path = PurePosixPath(name)
    if path.suffix == ".py":
        ast.parse(files[name], filename=name, feature_version=(3, 10))
    if path.suffix == ".json":
        json.loads(files[name])

for required in (
    "metadata.yaml",
    "main.py",
    "_conf_schema.json",
    "requirements.txt",
    "CHANGELOG.md",
    "README.md",
    "LICENSE",
):
    if not files[required]:
        raise ValueError(f"Missing {required}")
if not isinstance(json.loads(files["_conf_schema.json"]), dict):
    raise ValueError("Invalid config schema")
metadata = yaml.safe_load(files["metadata.yaml"])
plugin, tag = metadata["name"], metadata["version"]
if not re.fullmatch(r"astrbot_plugin_[a-z0-9_]+", plugin) or not re.fullmatch(
    r"v\d+\.\d+\.\d+", tag
):
    raise ValueError("Invalid plugin name or version")
if not re.search(
    r"^## v?" + re.escape(tag[1:]) + r"(?:\s|$)", files["CHANGELOG.md"].decode(), re.M
):
    raise ValueError("Missing changelog entry")
archive = destination / f"{plugin}-{tag}.zip"
with ZipFile(archive, "w") as bundle:
    for name, data in files.items():
        info = ZipInfo(f"{plugin}/{name}")
        info.create_system = 3
        info.external_attr = 0o100644 << 16
        bundle.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
with ZipFile(archive) as bundle:
    if bundle.testzip() or len(bundle.namelist()) != len(files):
        raise ValueError("ZIP verification failed")
    for name, data in files.items():
        if bundle.read(f"{plugin}/{name}") != data:
            raise ValueError(f"Content mismatch: {name}")
digest = hashlib.sha256(archive.read_bytes()).hexdigest()
archive.with_suffix(".zip.sha256").write_bytes(f"{digest}  {archive.name}\n".encode())
print(f"{archive.name}  {len(files)} files  {digest}")
