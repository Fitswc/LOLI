"""Prepare a separate Wine directory for 9-nine- Yukiiro DL (2020-05-20 CHS)."""

import hashlib
import shutil
import struct
import sys
from pathlib import Path

if len(sys.argv) != 3:
    sys.exit("Usage: python3 scripts/prepare-nine-zh.py source-dir new-dir")
source = Path(sys.argv[1]).resolve(strict=True)
dest = Path(sys.argv[2])
exe = source / "nine_yukiiro_DL_chs_20200520.exe"
pack = source / "chsdata.pck"
if not exe.is_file() or not (source / "data.xp3").is_file() or not (source / "plugin").is_dir():
    sys.exit("Missing DL Chinese launcher, data.xp3 or plugin. Check the source folder.")
if dest.exists() or dest.is_symlink():
    sys.exit(f"Destination exists, will not overwrite {dest}")

# Only this exact package has the verified Project tree and uncompressed layout.
blob = pack.read_bytes()
if hashlib.sha256(blob).hexdigest() != "a4e1f4a0bb27aa3205902fb6cfa9f9a63f70f2f07406509b924deddf1ff26c98":
    sys.exit("Unexpected chsdata.pck version. Nothing written.")

files = {}


def read_entry(pos, parent):
    end = pos
    while blob[end:end + 2] != b"\0\0":
        end += 2
    path = parent / blob[pos:end].decode("utf-16le")
    if not path.is_relative_to("Project") or ".." in path.parts:
        sys.exit("Invalid patch path. Nothing written.")
    info = end + 2
    if blob[info] == 3:
        count = struct.unpack_from("<I", blob, pos - 4)[0]
        child = info + 42
        for _ in range(count):
            child = read_entry(child, path)
        return child
    size, offset, stored = struct.unpack_from("<Q31xQQ", blob, info + 3)
    start = 44305 + offset
    if blob[info] != 2 or size != stored or start + size > len(blob):
        sys.exit("Invalid patch entry. Nothing written.")
    files[path] = blob[start:start + size]
    return info + 70


read_entry(0xab, Path())
if len(files) != 478 or sum(p.suffix == ".scn" for p in files) != 52:
    sys.exit("Unexpected patch file count. Nothing written.")

dest.mkdir(mode=0o700, parents=True)
for path, data in files.items():
    target = dest / path
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as output:
        output.write(data)
shutil.copy(exe, dest)
(dest / pack.name).write_bytes(blob)
for path in [source / "plugin", *source.glob("*.xp3"), *source.glob("*.sig")]:
    (dest / path.name).symlink_to(path)
print(f"Prepared {len(files)} Chinese localization files. Launch {dest / exe.name}")
