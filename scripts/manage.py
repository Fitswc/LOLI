"""Linux installer embedded in loli. It never launches a user game."""
import contextlib
from collections import Counter
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess as sp
import sys
import time
import select as select_io
import tarfile
import tempfile
import tomllib
import unicodedata
from urllib.parse import urlsplit


WINEHQ = "https://dl.winehq.org/wine-builds"
WINE_KEY = "D43F640145369C51D786DDEA76F1A20FF987672F"
REPOS = {"ge": "GloriousEggroll/proton-ge-custom", "umu": "Open-Wine-Components/umu-launcher",
         "dxvk": "doitsujin/dxvk", "vkd3d": "HansKristian-Work/vkd3d-proton"}
CHANNELS = ("stable", "staging", "devel", *REPOS)


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def run(*args, env=None, quiet=False, timeout=180):
    p = sp.run(args, check=True, env=env, timeout=timeout, stdout=sp.PIPE if quiet else None)
    if quiet:
        return p.stdout.decode(errors="replace").strip()


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fetch(url, path, resume=False):
    args = ["curl", "-q", "--proto", "=https", "--proto-redir", "=https", "-fL",
            "--connect-timeout", "20", "--retry", "0" if resume else "2", "--max-time", "1800" if resume else "60"]
    args += ["--progress-bar", "-C", "-"] if resume else ["-sS"]
    run(*args, "-o", path, url, timeout=5500 if resume else 200)


def download(url, sha, size=None):
    require(re.fullmatch("[0-9a-f]{64}", sha) and (size is None or size > 0), "Missing publisher SHA-256 or size")
    final = cache / sha
    part = cache / (sha + ".part")
    if final.is_file() and digest(final) == sha:
        return final
    if size and part.exists() and part.stat().st_size > size:
        part.unlink()
    if not part.exists() or (part.stat().st_size != size if size else digest(part) != sha):
        print("Downloading", url.rsplit('/',1)[-1], f"{size/1048576:.1f} MiB" if size else "", flush=True)
        for attempt in range(3):
            try:
                fetch(url, part, True)
                break
            except sp.CalledProcessError as e:
                if attempt == 2 or e.returncode not in (18, 28, 33, 56):
                    raise
                if e.returncode == 33:
                    part.unlink(missing_ok=True)
    if (size and part.stat().st_size != size) or digest(part) != sha:
        part.unlink()
        raise ValueError("Download verification failed. Installation blocked")
    part.replace(final)
    return final


def wine_catalog(tmp, channel):
    require(re.fullmatch("[a-z]+", distro), "Unknown Ubuntu codename")
    base = f"{WINEHQ}/ubuntu"
    dist = f"{base}/dists/{distro}"
    key = tmp/"winehq.key"
    fetch(WINEHQ+"/winehq.key", key)
    run("gpg", "--batch", "--dearmor", "-o", tmp/"keys.gpg", key)
    signed = tmp/"InRelease"
    fetch(dist+"/InRelease", signed)
    proof = run("gpgv", "--keyring", tmp/"keys.gpg", "--status-fd", "1", signed, quiet=True)
    require(f"VALIDSIG {WINE_KEY} " in proof, "WineHQ signing key mismatch")
    text = signed.read_text()
    require(f"\nCodename: {distro}\n" in text, "WineHQ release mismatch")
    index = "main/binary-amd64/Packages.gz"
    match = re.search(r"^ ([a-f0-9]{64}) +(\d+) "+re.escape(index)+"$", text, re.M)
    require(match, "WineHQ package index not found")
    packages = tmp/"Packages.gz"
    fetch(f"{dist}/{index}", packages)
    require(digest(packages) == match[1], "Invalid WineHQ index")
    with gzip.open(packages, "rt") as f:
        blocks = f.read().split("\n\n")
    result = []
    for block in blocks:
        item = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(" ") and ": " in line)
        if item.get("Package") != "wine-"+channel or item.get("Architecture") != "amd64":
            continue
        if "wine-"+channel+"-amd64" in item.get("Depends", ""):
            continue  # shortcut: only self-contained WoW64 builds, never unpack a partial split runtime.
        result.append((item["Version"], base+"/"+item["Filename"], item["SHA256"], int(item["Size"])))
    require(result, "No standalone WoW64 build for this Ubuntu release. Import Wine or use system Wine")
    return result


def name_ok(name):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+~-]{0,127}", name), "Invalid version name")
    return name


def installed(name):
    folder = store/name_ok(name)
    require(not folder.is_symlink(), "Runtime folder cannot be a symlink")
    data = json.loads((folder/".loli.json").read_text())
    entry = folder/data["entry"]
    require(entry.resolve(strict=True).is_relative_to(folder.resolve()), "Runtime path outside allowed folder")
    return data["channel"], entry


def link(path, target):
    require(path.is_symlink() or not path.exists(), f"Refusing to overwrite existing file {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not target:
        path.unlink(missing_ok=True)
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        new = Path(tmp)/"selected"
        new.symlink_to(target)
        new.replace(path)


def unpack(archive, dest):
    with archive.open("rb") as source:
        magic = source.read(8)
    if magic == b"!<arch>\n":
        # dpkg-deb -x never runs package maintainer scripts.
        run("dpkg-deb", "-x", archive, dest, timeout=600)
        return
    require(hasattr(tarfile, "data_filter"), "Upgrade Python for safe extraction")
    if magic.startswith(b"\x28\xb5\x2f\xfd") and sys.version_info < (3,14):
        expanded = dest.parent/"expanded.tar"
        run("zstd","-d",archive,"-o",expanded,timeout=600)
        archive = expanded
    with tarfile.open(archive, "r:*") as tf:
        tf.extractall(dest, filter="data")


def install(channel, version, archive, sha):
    require(channel in CHANNELS and re.fullmatch("[0-9a-f]{64}",sha), "Invalid source or SHA-256")
    name = name_ok(channel+"-"+version)
    target = store/name
    if target.exists():
        require(installed(name)[0] == channel and json.loads((target/".loli.json").read_text())["sha256"] == sha,
                "Another package uses this name. Choose a different version name")
        print("Installed", name)
        return target
    require(archive.is_file() and digest(archive) == sha, "Package SHA-256 mismatch")
    with tempfile.TemporaryDirectory(dir=store) as tmp:
        dest = Path(tmp)/"build"
        dest.mkdir()
        unpack(archive, dest)
        pattern = {"ge": "*/proton", "umu": "usr/bin/umu-run", "dxvk": "*/x64/dxgi.dll",
                   "vkd3d": "*/x64/d3d12.dll"}.get(channel, "**/bin/wine")
        entries = [p for p in dest.glob(pattern) if p.is_file() and p.resolve().is_relative_to(dest)]
        require(len(entries) == 1, f"Package must contain exactly one {pattern}")
        entry = entries[0]
        if channel in ("dxvk","vkd3d"):
            entry = entry.parent.parent
        else:
            require(os.access(entry, os.X_OK), "Cannot run runtime")
            if channel == "umu":
                lib = dest/"usr/lib/python3/dist-packages"
                if sp.run(["/usr/bin/python3", "-I", "-c", "import Xlib, six"], stderr=sp.DEVNULL).returncode:
                    sp.run(["apt-get", "download", "python3-xlib", "python3-six"], cwd=tmp, check=True, timeout=180)
                    for package in Path(tmp).glob("python3-*.deb"):
                        unpack(package, dest)
                # Keep the Python launcher and its import path together outside /usr.
                run(entry, "--version", env=dict(os.environ, PYTHONPATH=str(lib), PYTHONSAFEPATH="1"))
            elif channel == "ge":
                require((entry.parent/"toolmanifest.vdf").is_file(), "Missing GE-Proton manifest")
            else:
                run(entry, "--version", timeout=30)
        (dest/".loli.json").write_text(json.dumps(dict(channel=channel, entry=str(entry.relative_to(dest)), sha256=sha)))
        dest.rename(target)
    print("Installed", name)
    return target


def obtain(channel, version=None):
    rows = catalog(channel, latest=version is None)
    row = next((r for r in rows if not version or r[0] == version), None)
    require(row, "Release not found")
    version, url, sha, size = row
    return install(channel, version, download(url, sha, size), sha)


def game_id(value):
    require(value and not value.startswith("-") and all(c.isalnum() or c in "_-" for c in value), "Invalid game ID")
    return value


def selection(game):
    return root/"wine-default" if game == "@default" else root/"wine"/game_id(game)


def wine_for(game):
    for path in (selection(game), root/"wine-default"):
        if path.is_symlink():
            return path.resolve(strict=True)
    wine = shutil.which("wine")
    require(wine, "Install Wine and set the default version first")
    return Path(wine)


def umu_env(proton, prefix):
    umu = (root/"umu-run").resolve(strict=True)
    env = dict(os.environ, PROTONPATH=str(proton.parent), WINEPREFIX=str(prefix),
               PYTHONPATH=str(umu.parent.parent/"lib/python3/dist-packages"), PYTHONSAFEPATH="1",
               GAMEID="umu-default", UMU_FOLDERS_PATH=str(root/"steam-runtime"),
               HOME=str(prefix/"home"), XDG_DATA_HOME=str(prefix/"home/.local/share"))
    return umu, env


def select(game, name):
    path = selection(game)
    if game != "@default":
        require(not (root/"graphics"/(game+".toml")).exists(), "Reset graphics for this game first")
    if name == "reset":
        link(path, None)
        return
    if name.startswith("/"):
        entry = Path(name)
        require(entry.is_file() and os.access(entry, os.X_OK), "Select a trusted Wine executable")
        require(entry.resolve().name != "proton", "Enable UMU from the GE version list")
    else:
        kind, entry = installed(name)
        require(kind not in ("dxvk", "vkd3d"), "Select it in game graphics settings")
        if kind == "umu":
            require(game == "@default", "UMU is shared. Select global scope")
            return link(root/"umu-run", entry)
        if kind == "ge":
            require(game != "@default", "Select GE-Proton for a game to use a separate Proton prefix")
            if not (root/"umu-run").is_file():
                select("@default",obtain("umu").name)
            # Prime the selected Proton prefix without passing a game executable.
            prefix = root/"proton"/game
            require(not prefix.is_symlink(), "Refusing to write to an external prefix")
            (prefix/"home").mkdir(parents=True,exist_ok=True)
            umu, env = umu_env(entry, prefix)
            run("xvfb-run", "-a", umu, "createprefix", env=env, timeout=1800)
            require((prefix/"system.reg").is_file(), "Proton prefix initialization failed")
    link(path, entry)


def remove(name):
    folder = store/name_ok(name)
    kind, _ = installed(name)
    references = [root/"wine-default", root/"umu-run", *(root/"wine").glob("*")]
    if kind == "umu" and (root/"umu-run").is_symlink() and (root/"umu-run").resolve().is_relative_to(folder):
        require(not any(p.is_symlink() and p.resolve().name == "proton" for p in references),
                "Games still depend on UMU")
        link(root/"umu-run", None)
    for ref in references:
        require(not ref.is_symlink() or not ref.resolve().is_relative_to(folder), f"Still referenced by {ref}")
    for state in (root/"graphics").glob("*.toml"):
        require(name not in tomllib.loads(state.read_text())["packages"], f"Still in use by {state.stem}")
    require(folder.parent == store and not folder.is_symlink(), "Refusing to delete an external folder")
    shutil.rmtree(folder)
    print("Uninstalled", name)


def catalog(channel, latest=False):
    require(channel in CHANNELS and platform.machine() == "x86_64", "Only Linux x86_64 is supported")
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        tmp = Path(temp)
        if channel not in REPOS:
            return wine_catalog(tmp, channel)
        url = "https://api.github.com/repos/"+REPOS[channel]+"/releases"
        fetch(url+("/latest" if latest else "?per_page=30"), tmp/"index")
        data = json.loads((tmp/"index").read_bytes())
    result = []
    for release in ([data] if latest else data):
        if release["draft"] or release["prerelease"]:
            continue
        for asset in release["assets"]:
            name = asset["name"]
            sha = asset.get("digest") or ""
            if not sha.startswith("sha256:"):
                continue
            matches = {"ge": name.startswith("GE-Proton") and name.endswith(".tar.gz") and "arm" not in name and "aarch" not in name,
                       "umu": name.endswith("_amd64_ubuntu-"+distro+".deb"),
                       "dxvk": name.startswith("dxvk-") and name.endswith(".tar.gz"),
                       "vkd3d": name.startswith("vkd3d-proton-") and name.endswith((".tar.zst", ".tar.gz"))}
            if matches[channel]:
                link = asset["browser_download_url"]
                require(urlsplit(link).hostname == "github.com", "Invalid release source")
                result.append((release["tag_name"], link, sha[7:], asset["size"]))
                break
    require(result, "No verifiable build for this system")
    return result


def write_graphics(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staging = Path(tmp)/"state"
        lines = ['mode = '+json.dumps(value["mode"]), 'packages = '+json.dumps(value["packages"]), '[files]']
        lines.extend(f'"{rel}" = "{sha}"' for rel, sha in value["files"].items())
        staging.write_text("\n".join(lines))
        staging.replace(path)


def game_context(game):
    wine = wine_for(game)
    ge = wine.name == "proton"
    prefix = root/("proton" if ge else "prefixes")/game
    require(not prefix.is_symlink(), "Refusing to write to an external prefix")
    home = prefix/"home"
    env = dict(os.environ, HOME=str(home), WINEPREFIX=str(prefix), WINE=str(wine),
               XDG_DATA_HOME=str(home/".local/share"), XDG_CACHE_HOME=str(cache),
               WINEDEBUG="-all", WINEDLLOVERRIDES="mscoree=;mshtml=", WINETRICKS_GUI="none")
    if ge:
        wine, ge_env = umu_env(wine, prefix)
        env.update({k: ge_env[k] for k in ("PYTHONPATH","PYTHONSAFEPATH","PROTONPATH","GAMEID","UMU_FOLDERS_PATH")})
        env.pop("WINE")
    else:
        env["PATH"] = str(wine.parent)+":"+os.environ["PATH"]
        if (wine.parent/"wineserver").is_file():
            env["WINESERVER"] = str(wine.parent/"wineserver")
    return prefix, wine, env


def init_prefix(prefix, wine, env):
    (prefix/"home").mkdir(parents=True, exist_ok=True)
    if not (prefix/"system.reg").is_file():
        args = ["createprefix"] if "PROTONPATH" in env else ["wineboot", "-i"]
        if "PROTONPATH" in env:
            run("xvfb-run", "-a", wine, *args, env=env, timeout=1800)
        else:
            run("xvfb-run", "-a", "sh", "-c", '"$@" && wineserver -w', "init", wine, *args, env=env, timeout=480)
        require((prefix/"system.reg").is_file(), "Prefix initialization failed")


def vulkan(quiet=False):
    if not shutil.which("vulkaninfo"):
        if not quiet:
            print("vulkaninfo missing. Auto mode uses WineD3D")
        return False, False
    probe = sp.run(["vulkaninfo","--summary"], stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=20)
    text = probe.stdout.decode(errors="replace")
    devices = [line.strip() for line in text.splitlines() if "deviceName" in line or "deviceType" in line]
    if not quiet:
        print(*devices or ["No Vulkan device detected"], sep="\n")
    ok = probe.returncode == 0 and bool(devices)
    return ok, ok and bool(re.search("PHYSICAL_DEVICE_TYPE_(DISCRETE|INTEGRATED|VIRTUAL)_GPU", text))


def restore(prefix, state):
    if not state.is_file():
        return
    files = tomllib.loads(state.read_text())["files"]
    for rel, sha in files.items():
        require(re.fullmatch(r"(system32|syswow64)/d[a-z0-9]+\.dll", rel), "Invalid graphics record")
        dst = prefix/"drive_c/windows"/rel
        require(dst.parent.resolve().is_relative_to(prefix.resolve()), "System path outside allowed folder")
        backup = dst.with_suffix(".dll.loli-orig")
        if dst.exists() and digest(dst) != sha:
            require(not backup.exists(), f"{dst} changed externally. Check the original at {backup}")
            continue
        if backup.exists() or backup.is_symlink():
            backup.replace(dst)
        else:
            dst.unlink(missing_ok=True)
    state.unlink()


def graphics(game, mode, trial_root=None):
    require(mode in ("auto","wined3d","dxvk","vkd3d","reset"), "Invalid graphics backend")
    home = trial_root or root
    state = home/"graphics"/(game_id(game)+".toml")
    if mode == "reset":
        restore(home/"prefixes"/game, state)
        return
    if trial_root:
        ge = (home/"wine"/game).resolve().name == "proton"
        prefix = home/("proton" if ge else "prefixes")/game
    else:
        prefix, wine, env = game_context(game)
        ge = "PROTONPATH" in env
    if mode != "wined3d":
        available, gpu = vulkan(quiet=bool(trial_root))
        if mode == "auto":
            mode = ("vkd3d" if "d3d12.dll" in imports(game) else "dxvk") if gpu else "wined3d"
        require(available or mode == "wined3d", "Vulkan unavailable. Use WineD3D")
    packages = []
    files = {}
    if not ge and mode in ("dxvk","vkd3d"):
        for kind in (["dxvk","vkd3d"] if mode == "vkd3d" else ["dxvk"]):
            names = [d.name for d in store.glob(kind+"-*") if (d/".loli.json").exists()]
            name = max(names, key=lambda n: (store/n).stat().st_mtime) if names else obtain(kind).name
            packages.append(name)
        if not trial_root:
            init_prefix(prefix, wine, env)
        windows = prefix/"drive_c/windows"
        win64 = (windows/"syswow64/kernel32.dll").is_file()
        for name in packages:
            _, base = installed(name)
            for dest, arch in ([("system32","x64"),("syswow64","x32")] if win64 else [("system32","x32")]):
                if arch == "x32" and (base/"x86").is_dir():
                    arch = "x86"
                dlls = sorted((base/arch).glob("d*.dll"))
                require(dlls and all(re.fullmatch("d[a-z0-9]+[.]dll", p.name) for p in dlls), f"Missing {arch} DLL")
                for src in dlls:
                    files[dest+"/"+src.name] = src
    restore(home/"prefixes"/game, state)
    record = {"mode":"pending", "packages":packages, "files":{}}
    write_graphics(state, record)
    try:
        for rel, src in files.items():
            dst = windows/rel
            require(dst.parent.resolve().is_relative_to(prefix.resolve()), "System path outside allowed folder")
            backup = dst.with_suffix(".dll.loli-orig")
            require(not backup.exists() and not backup.is_symlink(), f"Backup already exists: {backup}")
            with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
                new = Path(tmp)/"new"
                shutil.copyfile(src, new)
                sha = digest(new)
                if dst.is_file() and digest(dst) == sha:
                    continue
                record["files"][rel] = sha
                write_graphics(state, record)
                if dst.exists() or dst.is_symlink():
                    dst.rename(backup)
                new.replace(dst)
        record["mode"] = mode
        write_graphics(state, record)
    except BaseException:
        restore(prefix, state)
        raise
    if not trial_root:
        print("Graphics", mode, "Proton builtin" if ge else " ".join(packages))


VC = {"80": "2005", "90": "2008", "100": "2010", "110": "2012", "120": "2013", "140": "2022"}
RECIPES = ["vcrun"+v for v in VC.values()] + [
    "d3dx9", "d3dx10", "d3dx11_43", "d3dcompiler_43", "d3dcompiler_47", "xact",
    "xinput", "dotnet35", "dotnet40", "dotnet48", "mono", "gecko", "corefonts"]
LOCALES = {932:"ja_JP", 936:"zh_CN", 950:"zh_TW", 949:"ko_KR"}
PACKAGES = {
    "Trial tools": "grim binutils",
    "Base tools": "curl gpg gpgv binutils xvfb xauth winetricks cabextract unzip zstd",
    "Fonts and locale": "fontconfig fonts-noto-cjk locales",
    "Video codecs": "ffmpeg gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav",
    "Vulkan and UMU": "vulkan-tools libvulkan1 libgl1-mesa-dri libglx-mesa0 python3-xlib bubblewrap",
}


def recipe(dll):
    match = re.fullmatch(r"(?:msvc[pr]|vcruntime|concrt|mfc)(80|90|100|110|120|140)(?:u|_\w+)?\.dll", dll)
    if match:
        return "vcrun"+VC[match[1]]
    for pattern, verb in (("d3dx9_", "d3dx9"), ("d3dx10_", "d3dx10"), ("xinput1_", "xinput"),
                          ("xaudio2_", "xact"), ("xactengine", "xact"), ("mscoree.", "mono"), ("mshtml.", "gecko")):
        if dll.startswith(pattern):
            return verb
    if dll.removesuffix(".dll") in ("d3dcompiler_43", "d3dcompiler_47", "d3dx11_43"):
        return dll[:-4]


def config(game):
    file = root/"games"/(game_id(game)+".toml")
    return tomllib.loads(file.read_text()) if file.exists() else {}


def imports(game, exe=None):
    path = Path(exe or config(game)["exe"]).resolve(strict=True)
    local = {f.name.lower(): f for f in path.parent.iterdir()
             if f.suffix.lower() == ".dll" and f.is_file() and not f.is_symlink()}
    pending, seen, needed = [path], set(), set()
    while pending:
        file = pending.pop()
        if file in seen:
            continue
        require(len(seen) < 64, "Too many local DLL dependencies. Check manually")
        seen.add(file)
        pe = run("objdump", "-p", file, quiet=True, timeout=10, env=dict(os.environ, LC_ALL="C"))
        for dll in re.findall(r"DLL Name:\s*([a-zA-Z0-9_.-]+\.dll)", pe, re.I):
            name = dll.lower()
            if name in local:
                pending.append(local[name])
            else:
                needed.add(name)
    return needed


def scan(game, exe=None):
    prefix, _, env = game_context(game)
    cfg = config(game)
    compat = cfg.get("compat", {})
    exe = Path(exe or cfg["exe"])
    missing, verbs, system = set(), set(), set()
    cp = compat.get("codepage", 0)
    locale = LOCALES.get(cp)
    if locale and locale+".utf8" not in run("locale", "-a", quiet=True).splitlines():
        system.add("Fonts and locale")
    fonts = run("fc-list", ":","family", quiet=True) if shutil.which("fc-list") else ""
    if "Noto Sans CJK" not in fonts:
        system.add("Fonts and locale")
    for pair in compat.get("fonts","").split(";"):
        if pair and pair.partition("=")[2] not in fonts:
            missing.add("Font "+pair.partition("=")[2])
    for tool in ("objdump","xvfb-run","xauth","winetricks","cabextract","unzip"):
        if not shutil.which(tool):
            system.add("Base tools")
    if decoder_gaps():
        system.add("Video codecs")
    required = imports(game, exe) if shutil.which("objdump") else set()
    log = root/"errors"/game
    failed = set(log.read_text().splitlines()) if log.is_file() else set()
    drive = prefix/"drive_c"
    for item in compat.get("requires", "").split(";"):
        if item:
            base, file = item.split(":",1)
            path = {"prefix":drive,"game":exe.parent,"server":Path("/")}[base]/file
            if not path.is_file():
                missing.add(item)
                if base == "prefix":
                    failed.add(path.name.lower())
    installed_verbs = prefix/"winetricks.log"
    done = set(installed_verbs.read_text().splitlines()) if installed_verbs.is_file() else set()
    with exe.open("rb") as f:
        f.seek(60)
        f.seek(int.from_bytes(f.read(4), "little")+4)
        x86 = f.read(2) == b"\x4c\x01"
    windows = drive/"windows"
    dlls = windows/("syswow64" if x86 and (windows/"syswow64/kernel32.dll").exists() else "system32")
    for name in required | failed:
        if not re.fullmatch(r"[a-z0-9_.-]+\.dll", name):
            continue
        verb = recipe(name)
        if verb in ("mono","gecko"):
            if "PROTONPATH" in env or (verb == "mono" and any(v.startswith("dotnet") for v in done)):
                continue
            directory = windows/("mono" if verb == "mono" else "system32/gecko")
            if not directory.is_dir():
                verbs.add(verb)
        elif not (dlls/name).is_file() or (name in failed and verb not in done):
            if verb and (verb not in done or name in failed):
                verbs.add(verb)
            elif name in failed or (prefix/"system.reg").exists():
                missing.add(name)
    section("Dependency scan")
    print("Libraries  ", " ".join(sorted(verbs)) or "None")
    print("Server tools", " ".join(sorted(system)) or "None")
    if missing:
        print(style("Review     ","33"), ", ".join(sorted(missing)))
    return verbs, system, locale


def packages(groups, locale=None):
    names = sorted({pkg for group in groups for pkg in PACKAGES[group].split()})
    print("System install", *names, "Locale", locale or "Unchanged")
    if input("Install these packages with sudo? Type yes to continue ").strip() != "yes":
        return False
    run("sudo","apt-get","install","-y","--no-remove","--no-install-recommends",*names,timeout=1800)
    if locale:
        run("sudo","localedef","-i",locale,"-f","UTF-8",locale+".UTF-8")
    return True


def addon(wine, env, verb):
    version = run(wine, "--version", env=env, quiet=True)
    major = re.match(r"wine-(10|11)\.", version)
    require(major, "Only Wine 10 and 11 have pinned Mono/Gecko installers")
    if verb == "gecko":
        ver = "2.47.4"
        hashes = {"x86":"26cecc47706b091908f7f814bddb074c61beb8063318e9efc5a7f789857793d6",
                  "x86_64":"e590b7d988a32d6aa4cf1d8aa3aa3d33766fdd4cf4c89c2dcc2095ecb28d066f"}
        if not (Path(env["WINEPREFIX"])/"drive_c/windows/syswow64/kernel32.dll").exists():
            del hashes["x86_64"]
    else:
        ver, sha = {"10":("9.4.0","cf6173ae94b79e9de13d9a74cdb2560a886fc3d271f9489acb1cfdbd961cacb2"),
                    "11":("10.4.1","071f4b2887e1c97a11d791ff3d65be9429eed6dec4c2708888bfd546ba358e23")}[major[1]]
        hashes = {"x86":sha}
    for arch, sha in hashes.items():
        name = f"wine-{verb}-{ver}-{arch}.msi"
        archive = download(f"https://dl.winehq.org/wine/wine-{verb}/{ver}/{name}", sha)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            path = Path(tmp)/name
            path.symlink_to(archive)
            run("xvfb-run","-a",wine,"msiexec","/i",path,"/qn",env=env,timeout=1200)


def provision(game, verbs):
    prefix, wine, env = game_context(game)
    init_prefix(prefix, wine, env)
    env.pop("WINEDLLOVERRIDES")
    for verb in sorted(verbs):
        require(verb in RECIPES, "Unsupported component")
        print("Installing", verb, flush=True)
        if "PROTONPATH" in env:
            require(verb not in ("mono","gecko"), "Use the components bundled with Proton")
            run("xvfb-run","-a",wine,"winetricks",verb,env=env,timeout=1800)
        elif verb in ("mono","gecko"):
            addon(wine, env, verb)
        else:
            run("xvfb-run","-a","winetricks","-q",verb,env=env,timeout=1800)


def repair(game, exe=None):
    automatic = exe is not None
    if not selection(game).is_symlink() and not (root/"wine-default").is_symlink() and not shutil.which("wine"):
        if not automatic and input("Wine not found. Type yes to install WineHQ stable ") != "yes":
            return
        select(game,obtain("stable").name)
    verbs, system, locale = scan(game, exe)
    if system and not automatic and packages(system, locale):
        verbs, system, _ = scan(game, exe)
    require("Base tools" not in system, "Install base tools in menu V first")
    if not automatic and input("Allow downloads for a trusted prefix and accept these licenses? Type yes to continue ") != "yes":
        return
    provision(game, verbs)
    remaining, _, _ = scan(game, exe)
    require(not remaining, "Components still missing after repair. Check the installation log")


def configure(path):
    global root, store, cache, distro
    os.umask(0o077)
    root = Path(path).resolve()
    store, cache = root/"runtimes", root/"cache"
    for folder in (store, cache):
        require(not folder.is_symlink(), "External runtime or cache folders are not allowed")
        folder.mkdir(parents=True, exist_ok=True)
    info = platform.freedesktop_os_release()
    distro = info.get("UBUNTU_CODENAME", info.get("VERSION_CODENAME",""))


@contextlib.contextmanager
def exclusive():
    fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        games = root/"games"
        games.mkdir(exist_ok=True)
        lock = os.open(games, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(lock)
    finally:
        os.close(fd)


def interactive():
    return sys.stdout.isatty() and os.environ.get("TERM","") not in ("","dumb")


def style(text, color="1;36"):
    if interactive() and "NO_COLOR" not in os.environ:
        return f"\033[{color}m{text}\033[0m"
    return text


def screen(title, game):
    clear = "\033[2J\033[H" if interactive() else "\n"
    print(clear + style("LOLI") + "  /  " + title + "  /  " + style("Global" if game == "@default" else game,"1"))


def width():
    return min(96,shutil.get_terminal_size().columns-1)


def cells(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def section(title):
    space = width()
    if space >= 57:
        print()
    print(style(title,"1")+"  "+style("-"*max(0,space-cells(title)-2),"2"))


def grid(items, title=None):
    space = width()
    columns = min(3,max(1,space//19))
    gap = space//columns
    if title:
        section(title)
    for i in range(0,len(items),columns):
        row = []
        for key,value in items[i:i+columns]:
            prefix = f"[{key.upper()}] " if title else key+"  "
            padding = gap-cells(prefix)-cells(str(value))
            row.append((style(prefix) if title else prefix)+str(value)+" "*max(1,padding))
        print("".join(row).rstrip())


GRAPHICS = {"auto":"Auto","wined3d":"WineD3D","dxvk":"DXVK","vkd3d":"VKD3D","reset":"Default"}
MEDIA = {"builtin":"Builtin codecs","software":"Software","native":"Prefer native"}


class SelectionCancelled(Exception):
    pass


def choose(items, labels=None, title="Select item"):
    require(items,"No items available")
    size = max(1,min(12,shutil.get_terminal_size().lines-7))
    pages = (len(items)+size-1)//size
    page = 0
    while True:
        start = page*size
        rows = [(str(n),(labels or {}).get(v,v)) for n,v in enumerate(items[start:start+size],start+1)]
        heading = title if pages == 1 else f"{title}  {page+1}/{pages}"
        if all(cells(k)+cells(v)<=15 for k,v in rows):
            grid(rows,heading)
        else:
            section(heading)
            for k,v in rows:
                print(style(f"[{k}]"),v)
        if pages > 1:
            grid([("N","Next page"),("P","Previous page")],"Pages")
        item = input("\nEnter number, Enter to cancel > ").strip().lower()
        if not item:
            raise SelectionCancelled
        if item in ("n","p") and pages > 1:
            page = (page+(1 if item=="n" else -1)) % pages
            if interactive():
                print("\033[2J\033[H"+style("LOLI")+"  /  "+title)
            continue
        require(item.isdecimal() and 1 <= int(item) <= len(items), "Invalid number")
        return items[int(item)-1]


# P7.4. Trials use disposable game and prefix copies, never the active service.
ENGINES = ("KiriKiri", "Unity", "BGI", "SiglusEngine", "Artemis", "NScripter", "Ren'Py", "PFS")
VIDEO = {".wmv", ".asf", ".mp4", ".avi", ".mpg", ".mpeg", ".webm", ".mkv", ".m4v", ".vob"}


def identify(exe):
    files = {p.name.lower() for p in exe.parent.iterdir()}
    def has(*suffixes):
        return any(s.endswith(suffixes) for s in files)
    with exe.open("rb") as f:
        data = f.read(4194304).lower().replace(b"\x00", b"")
    signals = [
        has(".xp3") or b"kirikiri" in data or b"tvp(kirikiri)" in data,
        "unityplayer.dll" in files or exe.stem.lower()+"_data" in files,
        "bgi.exe" in files or has(".arc") and (has(".bgi") or b"bgi" in data or "bgilib.dll" in files),
        "siglusengine.exe" in files or {"scene.pck","gameexe.dat"} <= files or b"siglusengine" in data,
        "artemis.exe" in files or b"artemis engine" in data or has(".pfs") and "system.iet" in files,
        has(".nsa", ".sar") or bool({"nscript.dat","nscr.exe","0.txt"} & files),
        {"renpy","game"} <= files or "renpy.exe" in files,
        has(".pfs",".pfs.000") or b"pf8\x01" in data,
    ]
    return next((name for name, match in zip(ENGINES,signals) if match),"Generic Wine")


def game_files(folder):
    count = 0
    for parent, dirs, files in os.walk(folder, onerror=raise_io):
        for name in dirs+files:
            count += 1
            require(count <= 100000, "Over 100,000 entries. Select a separate game folder")
            p = Path(parent)/name
            require(not p.is_symlink(), "Trials and transcoding do not follow symlinks in game folders")
            if not p.is_dir():
                require(p.is_file(), "Special file found. Copy stopped")
                yield p


def raise_io(error):
    raise error


def game_size(folder):
    require(folder not in (Path("/"), Path.home()) and not root.is_relative_to(folder),
            "Select a separate game folder to avoid copying the data folder recursively")
    return sum(p.stat().st_size for p in game_files(folder))


def saved_mode(game):
    state = root/"graphics"/(game+".toml")
    return tomllib.loads(state.read_text())["mode"] if state.is_file() else "reset"


def current(game):
    cfg = config(game)
    return dict(wine=str(wine_for(game)), cwd=(root/"game-cwd"/game).is_dir(),
                compat=cfg.get("compat",{}), graphics=saved_mode(game))


def signature(game):
    cfg = config(game)
    exe = Path(cfg["exe"]).resolve(strict=True)
    # Ignore save data and log timestamps. Include executable, patch and engine revisions.
    revisions = []
    for p in game_files(exe.parent):
        if any(part.lower() in ("save","saves","savedata","savedatafolder") for part in p.relative_to(exe.parent).parts[:-1]):
            continue
        if p.suffix.lower() in (".exe",".dll",".xp3",".pck",".pfs",".arc",".nsa",".rpa",".dat",".tpm",".ks",".tjs",".patch",".pak",".bin") or is_video(p):
            stat = p.stat()
            revisions.append((str(p.relative_to(exe.parent)),stat.st_size,stat.st_mtime_ns))
    runtimes = [(p.parent.name,p.stat().st_mtime_ns) for p in sorted(store.glob("*/.loli.json"))]
    wine = wine_for(game)
    info = [cfg,current(game),sorted(revisions),runtimes,wine.stat().st_mtime_ns,
            (root/"umu-run").resolve().as_posix(),os.stat("/var/lib/dpkg/status").st_mtime_ns if Path("/var/lib/dpkg/status").is_file() else 0,
            platform.release(),distro,run("locale","-a",quiet=True)]
    return hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()


def write_game(path, cfg):
    def fields(values):
        return [k+" = "+json.dumps(v,ensure_ascii=False) for k,v in values.items() if k != "compat"]
    out = fields(cfg)
    if cfg.get("compat"):
        out += ["[compat]",*fields(cfg["compat"])]
    text = "\n".join(out)+"\n"
    tomllib.loads(text)
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp)/"game"
        staged.write_text(text)
        staged.replace(path)


def candidates(game, engine, video):
    base = current(game)
    profiles = []
    def add(label, profile):
        if not any(p == profile for _,p in profiles):
            profiles.append((label,profile))
    add("Current settings",base)
    compat = dict(base["compat"])
    locales = run("locale","-a",quiet=True)
    if engine in ("KiriKiri","SiglusEngine","BGI","NScripter","Artemis","PFS"):
        if not compat.get("codepage") and "ja_JP.utf8" in locales:
            compat["codepage"] = 932
        if not compat.get("fonts") and shutil.which("fc-list") and "Noto Sans CJK JP" in run("fc-list",":","family",quiet=True):
            compat["fonts"] = "MS Gothic=Noto Sans CJK JP"
    rec = dict(base, cwd=True, compat=compat)
    add(engine+" working directory", rec)
    installed_versions = {}
    for channel in ("stable","staging","devel","ge"):
        entries = sorted(store.glob(channel+"-*/.loli.json"),key=lambda p:p.stat().st_mtime_ns,reverse=True)
        if entries:
            installed_versions[channel] = str(installed(entries[0].parent.name)[1])
    if shutil.which("wine"):
        installed_versions.setdefault("stable",shutil.which("wine"))
    for kind in ("stable","staging","devel"):
        if kind in installed_versions:
            add(kind,dict(rec,wine=installed_versions[kind]))
    if "zh_CN.utf8" in locales:
        zh = dict(compat, codepage=936)
        if not zh.get("dlls") and engine in ("KiriKiri","PFS","SiglusEngine"):
            zh["dlls"] = "dinput8=n,b;version=n,b"
        if not base["compat"].get("fonts") and compat.get("fonts"):
            zh["fonts"] = "SimSun=Noto Serif CJK SC"
        add("Chinese (SC) and DLLs",dict(rec,compat=zh,wine=installed_versions.get("staging",rec["wine"])))
    if video:
        for mode in ("builtin","software","native"):
            add("Media "+mode,dict(rec,compat=dict(compat,video=mode)))
    add("WineD3D",dict(rec,graphics="wined3d"))
    if any(store.glob("dxvk-*/.loli.json")) and vulkan(quiet=True)[1]:
        add("DXVK",dict(rec,graphics="dxvk"))
    if "ge" in installed_versions and (root/"umu-run").is_file() and (root/"steam-runtime").exists():
        add("GE-Proton + UMU",dict(rec,wine=installed_versions["ge"],graphics="reset"))
    return profiles[:12]


def copy_tree(source, target):
    run("cp","-a","--reflink=auto","--",source,target,timeout=300)


def prepare_trial(game, profile, tmp):
    cfg = config(game)
    source = Path(cfg["exe"]).resolve()
    folder = tmp/"game"
    copy_tree(source.parent,folder)
    exe = folder/source.name
    data = tmp/"loli"
    wine = Path(profile["wine"])
    ge = wine.name == "proton"
    kind = "proton" if ge else "prefixes"
    origin = root/kind/game
    prefix = data/kind/game
    prefix.parent.mkdir(parents=True)
    if origin.exists():
        require(not origin.is_symlink(), "Refusing to copy an external prefix")
        copy_tree(origin,prefix)
        require(not any(p.is_symlink() for p in (prefix/"drive_c",prefix/"drive_c/windows",prefix/"home")),
                "Refusing to write outside the prefix via symlink")
        game_link = prefix/"drive_c/Game"
        if game_link.is_symlink():
            game_link.unlink()
    if ge:
        link(data/"runtimes/ge",wine.parent)
        wine = data/"runtimes/ge/proton"
        for name in ("umu-run","steam-runtime"):
            link(data/name,root/name)
    link(data/"wine"/game,wine)
    if profile["cwd"]:
        (data/"game-cwd"/game).mkdir(parents=True)
    write_game(data/"games"/(game+".toml"), dict(cfg,exe=str(exe),compat=profile["compat"]))
    state = root/"graphics"/(game+".toml")
    shadow = data/"graphics"/state.name
    if state.exists() and not ge:
        shadow.parent.mkdir()
        shutil.copyfile(state,shadow)
    if ge or profile["graphics"] != saved_mode(game) or (profile["graphics"] != "reset" and not shadow.exists()):
        if profile["graphics"] == "dxvk" and not (prefix/"system.reg").is_file():
            raise ValueError("DXVK trials require an initialized Wine prefix")
        graphics(game,profile["graphics"],data)
    return exe


def trial(game, profile, tmp, audio, poll):
    cfg = config(game)
    exe = prepare_trial(game,profile,tmp)
    unit = "loli-probe-"+tmp.name
    cmd = ["systemd-run","--user","--quiet","--wait","--pipe","--collect","--expand-environment=no",
           "--unit="+unit,"--property=RuntimeDirectory="+unit,"--property=RuntimeDirectoryMode=0700",
           "--property=RuntimeMaxSec=50s","--property=TimeoutStopSec=2s","--property=PrivateNetwork=yes",
           "--property=ProtectSystem=strict","--property=ReadWritePaths="+str(tmp),
           "--property=PrivateTmp=yes","--property=TemporaryFileSystem=/tmp/.X11-unix:mode=0700",
           "--setenv=LOLI_HEADLESS_WORKER=1","--setenv=LOLI_TRIAL=1","--setenv=XDG_DATA_HOME="+str(tmp),
           "--setenv=HOME="+str(tmp),"--setenv=PATH","--",os.environ["LOLI_BIN"],"play",game,
           "--size",cfg["size"],"--",str(exe),*cfg.get("args",[])]
    if audio:
        cmd.append("-audio_on")
    with (tmp/"stderr").open("wb") as log:
        process = sp.Popen(cmd,stdin=sp.DEVNULL,stdout=sp.DEVNULL,stderr=log,cwd=tmp)
        try:
            until = time.monotonic()+58
            while process.poll() is None:
                if time.monotonic() >= until:
                    raise ValueError("Trial service timed out")
                poll()
                time.sleep(0.2)
        finally:
            if process.poll() is None:
                sp.run(["systemctl","--user","stop",unit],timeout=10,check=False)
                process.wait(timeout=10)
    result = tmp/"loli/observation.json"
    errors = tmp/"loli/errors"/game
    lines = errors.read_text(errors="replace").splitlines() if errors.is_file() else []
    if not result.is_file():
        with (tmp/"stderr").open("rb") as f:
            f.seek(max(0,(tmp/"stderr").stat().st_size-600))
            reason = f.read().decode(errors="replace")
        observed = dict(result="Timed out or exited early",exit=process.returncode,detail=reason or f"Trial service exited with {process.returncode} without window observations")
    else:
        observed = json.loads(result.read_text())
        if process.returncode:
            observed["service_exit"] = process.returncode
    return diagnose(observed,lines)


def diagnose(observed, lines):
    normalize_attempt(observed)
    warnings = list(dict.fromkeys(s[7:] or "Legacy video flag" for s in lines if s.startswith("!video")))
    dlls = sorted(set(s for s in lines if not s.startswith("!video")))
    if dlls:
        observed["dlls"] = dlls
    if warnings:
        observed["media_errors"] = warnings
        observed["video"] = "Video playback issue" if any(re.search(
            "missing decoder|missing plugin|no decoder|not-negotiated|failed to.*(decode|render|connect)",
            s,re.I) for s in warnings) else "Video warning, review needed"
    if observed["result"] in ("Timed out or exited early","No stable window detected"):
        observed["startup"] = "Game failed to start"
    elif observed["result"] in ("Display changed","Static display, verify manually"):
        observed["startup"] = "Game window detected"
    else:
        observed["startup"] = "Startup issue, review needed"
    return observed


def report_path(game):
    return root/"reports"/(game_id(game)+".json")


def save_report(game, report):
    path = report_path(game)
    path.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp)/"report"
        staged.write_text(json.dumps(report,ensure_ascii=False,indent=2))
        staged.replace(path)


# Older reports and observer binaries store localized status values.
LEGACY_STATUS = {
    "未测": "Not tested",
    "有信号": "Signal detected",
    "采样静音": "Silent sample",
    "采集失败": "Capture failed",
    "疑似错误弹窗": "Possible error dialog",
    "持续黑屏": "Persistent black screen",
    "画面变化": "Display changed",
    "画面静止，需确认": "Static display, verify manually",
    "按键后画面变化": "Display changed after keypress",
    "响应未确认": "Response unconfirmed",
    "未发送": "Not sent",
    "未检测到稳定窗口": "No stable window detected",
    "通用 Wine": "Generic Wine",
    "当前配置": "Current settings",
    "简中与 DLL": "Chinese (SC) and DLLs",
    "超时或提前退出": "Timed out or exited early",
    "视频播放异常": "Video playback issue",
    "视频警告，待复查": "Video warning, review needed",
    "游戏未能启动": "Game failed to start",
    "检测到游戏窗口": "Game window detected",
    "启动异常，待复查": "Startup issue, review needed",
    "未安装，保留预检结果": "Not installed. Preflight results kept",
    "已安装，重新验证": "Installed, retesting",
    "已重检，仍缺少组件": "Still missing components after retest",
    "试配中": "Testing",
    "准备失败": "Setup failed",
    "检测到画面，待人工确认": "Display detected, verify manually",
    "检测到窗口，待人工确认": "Window detected, verify manually",
    "未找到可用配置": "No working configuration found",
    "已取消": "Cancelled",
    "未发现独立视频": "No standalone videos",
    "视频无法播放": "Video unplayable",
    "文件解码通过": "Files decoded successfully",
    "解码工具不全，未完成验证": "Incomplete check, missing decoders",
    "已应用，待人工确认": "Applied, verify manually",
    "正文语言和字形": "Text language and fonts",
    "画面和输入": "Display and input",
    "保存并重启读档": "Save, restart and load",
    "视频开始、结束及恢复操作": "Video start, end and return to game",
    "跳过视频": "Skip video",
    "音画同步": "Audio sync",
    "通过": "Pass",
    "失败": "Fail",
    "不适用": "N/A",
    "已重置": "Reset",
    "视频解码错误": "Video decode error",
    "已应用，存在失败": "Applied, verification failed",
    "已应用，人工验收通过": "Applied, verification passed",
    "已应用，人工验收未完成": "Applied, verification incomplete",
}


def normalize_attempt(item):
    for key in ("result","startup","video","input","audio"):
        if key in item:
            item[key] = LEGACY_STATUS.get(item[key],item[key])
    if "label" in item:
        label = item["label"].replace("（修复后重试）"," (after repair)")
        for old in ("通用 Wine","当前配置","简中与 DLL"):
            label = label.replace(old,LEGACY_STATUS[old])
        item["label"] = label.replace(" 工作目录"," working directory").replace("媒体 ","Media ")


def load_report(game):
    path = report_path(game)
    if not path.is_file():
        return {}
    report = json.loads(path.read_text())
    for section in (report,report.get("media",{}),report.get("before_repair",{})):
        if "state" in section:
            section["state"] = LEGACY_STATUS.get(section["state"],section["state"])
    for key in ("engine","repair"):
        if key in report:
            value = report[key]
            report[key] = LEGACY_STATUS.get(value,value.replace("安装失败 ","Install failed: ",1))
    for item in report.get("attempts",[]):
        normalize_attempt(item)
    if "checks" in report:
        report["checks"] = {LEGACY_STATUS.get(k,k):LEGACY_STATUS.get(v,v) for k,v in report["checks"].items()}
    return report


def trial_name(label):
    return MEDIA.get(label.removeprefix("Media "),label)


def results(report):
    counts = Counter(item["result"] for item in report["attempts"])
    return "   ".join(f"{result} x {count}" for result,count in counts.most_common())


def attempts(report):
    rows = report["attempts"]
    if not rows:
        print("Waiting for first result")
        return
    pad = max(cells(trial_name(item["label"])) for item in rows)
    for i,item in enumerate(rows,1):
        name = trial_name(item["label"])
        mark = "*" if i == report.get("best") else " "
        detail = item["result"]
        if item.get("startup") == "Game failed to start":
            detail = "Game failed to start / "+detail
        if item.get("dlls") and "!video" not in item["dlls"]:
            detail += "  Missing DLL "+" ".join(item["dlls"])
        if item.get("service_exit"):
            detail += f"  Service exit {item['service_exit']}"
        if item.get("video"):
            detail += "  "+item["video"]
        if item.get("input"):
            detail += "  "+item["input"]
        if item.get("audio"):
            detail += "  Audio "+item["audio"]
        print(f"{mark}{i:2}  {name}"+" "*(pad-cells(name)+2)+detail)


def display_report(game):
    report = load_report(game)
    if report:
        print(style(report["state"],"1")," ",results(report))
        if report.get("media"):
            section("Video preflight")
            show_media(report["media"])
        if report.get("repair"):
            print("Component repair",report["repair"])
        section("Trials and results")
        attempts(report)
        warnings = list(dict.fromkeys(line for a in report["attempts"] for line in a.get("media_errors",[])))
        if warnings:
            section("Wine video log / D for full report")
            for line in warnings[:4]:
                print(repr(line[:240]))
        if "best" in report:
            print("* Recommended")
        if report.get("checks"):
            section("Verify")
        for name,state in report.get("checks",{}).items():
            print(name," ",state)
    else:
        print("No trials recorded")
    log = root/"errors"/game
    if log.exists():
        section("Last run")
        print(repr(log.read_text()[:4096]) or "None")
    return report


def preflight(folder, paths, report, allow_install, poll=None):
    media = inspect_media(folder,paths,poll)
    report["media"] = media
    show_media(media)
    if not allow_install or not media["missing"] or "repair" in report:
        return
    report["repair"] = "Not installed. Preflight results kept"
    try:
        installed = packages(["Video codecs"])
    except (OSError,sp.SubprocessError) as error:
        report["repair"] = "Install failed: "+str(error)
        print(report["repair"])
        return
    if installed:
        report["before_repair"] = media
        report["repair"] = "Installed, retesting"
        report["media"] = inspect_media(folder,paths,poll)
        if report["media"]["missing"]:
            report["repair"] = "Still missing components after retest"
        show_media(report["media"])


def search(game, poll=None):
    menu_run = poll is None
    cfg = config(game)
    exe = Path(cfg["exe"]).resolve(strict=True)
    engine = identify(exe)
    missing = [tool for tool in ("swaymsg","grim","objdump") if not shutil.which(tool)]
    if missing and poll is None and packages(["Trial tools"]):
        missing = [tool for tool in missing if not shutil.which(tool)]
    require(not missing,"Install trial tools with option 5: "+" ".join(missing))
    size = game_size(exe.parent)
    prefix_bytes = max([int(run("du","-sb",p,quiet=True).split()[0])
                        for p in (root/"prefixes"/game,root/"proton"/game) if p.is_dir()] or [0])
    peak = size+max(prefix_bytes,2*1024**3)+512*1024**2
    work = Path.home()/".cache"
    work.mkdir(exist_ok=True)
    require(not work.resolve().is_relative_to(exe.parent),"Cannot create trial copy inside game folder")
    print("Detected engine",engine,f"  Estimated space per trial: {peak/1024**3:.2f} GiB")
    require(shutil.disk_usage(work).free >= peak,"Insufficient space for trials")
    paths = media_files(exe.parent)
    video = bool(paths) or bool(imports(game) & MEDIA_DLLS)
    report = dict(engine=engine,attempts=[],state="Testing")
    index = 0
    expanded = False
    def progress():
        screen("Auto-detect",game)
        if not index:
            print("Checking media files:",len(paths),flush=True)
            return
        print(f"\n{style(f'[{index}/{len(profiles)}]')}  Testing  {trial_name(label)}\n")
        if report.get("media"):
            print("Preflight",report["media"]["state"])
        if expanded:
            attempts(report)
        elif report["attempts"]:
            print(results(report))
        else:
            print("Waiting for first result")
        print("\nUp to 50 seconds per run")
        print(style("[C]"),"Cancel  ",style("[L]"), "Hide details" if expanded else "Show details", "  Press Enter to confirm",flush=True)

    if poll is None:
        if input("Test a temporary copy and send Enter to the game. Trusted games only. Type yes to start ") != "yes":
            return
        def poll():
            nonlocal expanded
            if select_io.select([sys.stdin],[],[],0)[0]:
                line = sys.stdin.readline()
                if not line or line.strip().lower()=="c":
                    raise KeyboardInterrupt
                if line.strip().lower()=="l":
                    expanded = not expanded
                    progress()
    print("C + Enter cancels. L + Enter toggles details. Up to 50 seconds per run",flush=True)
    try:
        if video:
            preflight(exe.parent,paths,report,menu_run,poll)
        profiles = candidates(game,engine,video)
        report["signature"] = signature(game)
        audio = cfg["audio"] and all(shutil.which(p) for p in ("pipewire","wireplumber","pipewire-pulse","ffmpeg","pactl"))
        for index,(label,profile) in enumerate(profiles,1):
            if interactive():
                progress()
            else:
                print(f"[{index}/{len(profiles)}] {trial_name(label)}",end="  ",flush=True)
            poll()
            try:
                with tempfile.TemporaryDirectory(dir=work,prefix="trial-") as tmp:
                    outcome = trial(game,profile,Path(tmp),audio,poll)
            except (OSError,sp.SubprocessError,ValueError) as error:
                outcome = dict(result="Setup failed",detail=str(error))
            report["attempts"].append(dict(label=label,profile=profile,**outcome))
            if outcome.get("media_errors") and "media" not in report:
                preflight(exe.parent,paths,report,menu_run,poll)
                if "before_repair" in report:
                    report["signature"] = signature(game)
                    profiles.insert(index,(label+" (after repair)",profile))
                    del profiles[12:]
                    save_report(game,report)
                    continue
            if not interactive():
                print(outcome["result"],outcome.get("input",""),outcome.get("audio",""),flush=True)
            save_report(game,report)
            if outcome.get("dlls"):
                continue
            if outcome["result"] == "Display changed" and outcome.get("video")!="Video playback issue":
                report.update(best=index,state="Display detected, verify manually")
                break
            if outcome["result"] in ("Display changed","Static display, verify manually") and "best" not in report:
                report["best"] = index
        else:
            report["state"] = "Window detected, verify manually" if "best" in report else "No working configuration found"
    except KeyboardInterrupt:
        report["state"] = "Cancelled"
        report.pop("best",None)
        if "signature" not in report:
            report["signature"] = signature(game)
    save_report(game,report)
    if not interactive():
        print(report["state"])
    return report

MEDIA_DLLS = {"quartz.dll","amstream.dll","mf.dll","mfplat.dll","mfreadwrite.dll","winmm.dll","mciqtz32.dll","mciavi32.dll"}


def is_video(path):
    if path.suffix.lower() in VIDEO:
        return True
    with path.open("rb") as f:
        head = f.read(32)
    return (head.startswith((bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"),
                             b"\x1a\x45\xdf\xa3",b"\x00\x00\x01\xba",b"FLV\x01"))
            or head.startswith(b"RIFF") and head[8:12]==b"AVI "
            or head[4:8]==b"ftyp")


def media_files(folder):
    return sorted(p for p in game_files(folder) if is_video(p))


def decoder_gaps():
    tools = [tool for tool in ("ffmpeg","ffprobe","gst-inspect-1.0","gst-launch-1.0")
             if not shutil.which(tool)]
    if "gst-inspect-1.0" in tools:
        return tools
    plugins = ("avdec_h264","avdec_h265","avdec_vc1","avdec_wmv3","avdec_wmv2","avdec_vp9",
               "avdec_mpeg2video","avdec_aac","avdec_wmav2","avdec_wmalossless","opusdec","vorbisdec",
               "decodebin","uridecodebin","asfdemux","mpegpsdemux","qtdemux","matroskademux","avidemux")
    return tools+[p for p in plugins if sp.run(["gst-inspect-1.0","--exists",p],
                 stdout=sp.DEVNULL,stderr=sp.DEVNULL,timeout=20).returncode]



def media_info(path, *, allow_audio=False):
    proc = sp.run(["ffprobe","-v","error","-protocol_whitelist","file","-show_entries",
                 "format=format_name,duration:stream=codec_type,codec_name,width,height",
                 "-of","json",path],capture_output=True,timeout=30)
    require(not proc.returncode,proc.stderr[:1024].decode(errors="replace") or "ffprobe cannot read file")
    info = json.loads(proc.stdout)
    if not any(s["codec_type"]=="video" for s in info.get("streams",[])):
        if allow_audio and any(s["codec_type"]=="audio" for s in info.get("streams",[])):
            return None
        raise ValueError("No readable video track")
    return info


def decode(path, backend="FFmpeg", audio=False, poll=None):
    if backend=="FFmpeg":
        command = ["ffmpeg","-nostdin","-v","error","-xerror","-abort_on","empty_output_stream",
                   "-protocol_whitelist","file","-i",path,"-map","0:v:0","-map","0:a?","-f","null","-"]
    else:
        command = ["gst-launch-1.0","-q","uridecodebin","uri="+path.as_uri(),"name=d"]
        for kind in (["video","audio"] if audio else ["video"]):
            command += ["d.","!","queue","!",kind+"/x-raw","!","fakesink","sync=false"]
    with tempfile.TemporaryFile() as log, sp.Popen(command,stdin=sp.DEVNULL,stdout=sp.DEVNULL,stderr=log) as proc:
        until = time.monotonic()+1800
        try:
            while proc.poll() is None:
                if poll:
                    poll()
                require(time.monotonic()<until,backend+" decode timeout")
                time.sleep(0.15)
        finally:
            if proc.poll() is None:
                proc.kill()
        log.seek(0)
        detail = log.read(2048).decode(errors="replace").strip()
        require(not proc.returncode and not (backend=="FFmpeg" and detail),
                detail or f"{backend} exited with {proc.returncode}")


def inspect_media(folder, paths, poll=None):
    gaps = decoder_gaps()
    result = dict(missing=gaps,files=[],state="No standalone videos")
    if gaps:
        print("Missing tools"," ".join(gaps),flush=True)
    for i,path in enumerate(paths,1):
        item = dict(path=str(path.relative_to(folder)),errors={})
        print(f"[{i}/{len(paths)}] Checking media",repr(item["path"]),flush=True)
        try:
            info = media_info(path,allow_audio=True)
            if not info:
                continue
            item["format"] = info["format"]["format_name"]
            item["codecs"] = [s.get("codec_name","unknown") for s in info["streams"]]
            audio = any(s["codec_type"]=="audio" for s in info["streams"])
            for backend in ("FFmpeg","GStreamer"):
                try:
                    decode(path,backend,audio,poll)
                except (OSError,ValueError,sp.SubprocessError) as error:
                    item["errors"][backend] = str(error)
        except (OSError,ValueError,sp.SubprocessError) as error:
            item["errors"]["ffprobe"] = str(error)
        result["files"].append(item)
    rows = result["files"]
    if any("ffprobe" in r["errors"] or len(r["errors"])==2 for r in rows):
        result["state"] = "Video unplayable"
    elif any(r["errors"] for r in rows):
        result["state"] = "Video playback issue"
    elif rows:
        result["state"] = "Files decoded successfully"
    if any(t in gaps for t in ("ffprobe","ffmpeg","gst-launch-1.0")):
        result["state"] = "Incomplete check, missing decoders"
    return result


def show_media(media):
    print("Preflight",media["state"])
    if media["missing"]:
        print("Missing tools"," ".join(media["missing"]))
    for item in media["files"]:
        print(repr(item["path"]),item.get("format","")," / ".join(item.get("codecs",[])))
        if not item["errors"]:
            print("  FFmpeg and GStreamer both decoded to the end")
        for backend,reason in item["errors"].items():
            print(" ",backend,repr(reason[:320]))


def transcode(path, info, work, cap):
    # Use the container, not the filename. Engines can request ASF as movie/*.dat.
    fmt = info["format"]["format_name"].split(",")[0]
    if fmt=="matroska" and path.suffix.lower()==".webm":
        fmt = "webm"
    if fmt=="mov" and path.suffix.lower()!=".mov":
        fmt = "mp4"
    video,audio = {"asf":("wmv2","wmav2"),"mpeg":("mpeg2video","mp2"),
                   "webm":("libvpx-vp9","libopus"),"avi":("mpeg4","libmp3lame")}.get(fmt,("libx264","aac"))
    require(fmt in ("asf","mpeg","webm","avi","mov","mp4","matroska","flv"),"Unsupported for transcoding: "+fmt)
    output = work/("converted."+fmt)
    print("Transcode",repr(path.name),fmt,video,audio,flush=True)
    run("ffmpeg","-nostdin","-n","-xerror","-loglevel","error","-protocol_whitelist","file",
        "-i",path,"-map","0:v:0","-map","0:a?","-vf","pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v",video,"-pix_fmt","yuv420p","-b:v","4M","-c:a",audio,"-ac","2",
        "-af","aresample=async=1,asetpts=STARTPTS+N/SR/TB",
        "-f",fmt,"-fs",str(cap),output,timeout=3600)
    require(output.stat().st_size < cap,"Transcoding size limit exceeded")
    result = media_info(output)
    for obj in (info,result):
        require("duration" in obj["format"],"Unknown duration. Cannot verify transcoding")
    require(abs(float(result["format"]["duration"])-float(info["format"]["duration"])) < 0.5,
            "Duration mismatch after transcoding")
    def tracks(meta):
        return sum(s["codec_type"]=="audio" for s in meta["streams"])
    require(tracks(info)==tracks(result),"Audio track count changed after transcoding")
    decode(output)
    decode(output,"GStreamer",tracks(result)>0)
    return output


def convert_game(game, path, new_id):
    cfg = config(game)
    exe = Path(cfg["exe"]).resolve(strict=True)
    folder = exe.parent
    config_path = root/"games"/(game_id(new_id)+".toml")
    require(new_id != game and not any(os.path.lexists(root/d/new_id) for d in
            ("prefixes","proton","wine","copies","game-cwd","auto")) and not os.path.lexists(config_path),
            "Use a new game ID")
    size = game_size(folder)
    paths = media_files(folder)
    if path is not None:
        require(path in paths,"Only standalone game videos are allowed")
        paths = [path]
    jobs = []
    for source in paths:
        info = media_info(source,allow_audio=path is None)
        if info:
            jobs.append((source,info,max(source.stat().st_size*4,256*1024**2)))
    require(jobs,"No standalone videos to convert")
    copies = root/"copies"
    copies.mkdir(exist_ok=True)
    require(not copies.is_symlink() and not copies.resolve().is_relative_to(folder),"Invalid copy folder")
    # Bound expansion for low bitrate sources and keep disk space for the prefix.
    peak = size+sum(cap for _,_,cap in jobs)+2*1024**3
    require(shutil.disk_usage(copies).free > peak,"Insufficient space for transcoded copy")
    print(f"Videos: {len(jobs)}. Estimated space including runtime: {peak/1024**3:.2f} GiB",flush=True)
    with tempfile.TemporaryDirectory(dir=copies) as tmp:
        copy = Path(tmp)/"game"
        copy_tree(folder,copy)
        for source,info,cap in jobs:
            dst = copy/source.relative_to(folder)
            require(dst.resolve(strict=True).is_relative_to(copy) and dst.is_file(),"Invalid file in copy")
            transcode(dst,info,Path(tmp),cap).replace(dst)
        target = copies/new_id
        require(not target.exists() and not target.is_symlink(), "Destination copy already exists")
        copy.rename(target)
        try:
            write_game(config_path,dict(cfg,exe=str(target/exe.name)))
        except BaseException:
            target.rename(copy)
            raise
    print("Created separate copy",new_id,target)


def automatic_copy(game):
    print("Transcode all standalone videos in a new copy. Originals kept. Subtitles or extra tracks may be lost.")
    new_id = game+"-video"
    if (root/"games"/(new_id+".toml")).exists():
        new_id = game_id(input(f"{new_id} exists. Enter a new game ID > ").strip())
    if input(f"Only convert authorized files. Type yes to create {new_id} > ")!="yes":
        return
    if any(not shutil.which(tool) for tool in ("ffmpeg","ffprobe","gst-launch-1.0")):
        if not packages(["Video codecs"]):
            return
    convert_game(game,None,new_id)
    if input("Type yes to auto-detect settings for the copy, Enter to go back > ")=="yes":
        report = search(new_id)
        if report:
            display_report(new_id)


def media_menu(game):
    cfg = config(game)
    folder = Path(cfg["exe"]).resolve().parent
    option = choose(["Check codecs","Media backend","SSH frame rate","Transcode copy","Install codecs","Silent SSH preview, any key skips","Auto-copy and convert all videos"],title="Video actions")
    if option.startswith("Install"):
        if packages(["Video codecs"]):
            print("Installed. Check videos again")
    elif option.startswith("Auto"):
        automatic_copy(game)
    elif option in ("Media backend","SSH frame rate"):
        screen(option,game)
        prefs = cfg.setdefault("compat",{})
        if option=="Media backend":
            prefs["video"] = choose(["Default",*MEDIA],MEDIA,"Decoder").replace("Default","")
        else:
            prefs["fps"] = int(choose(["10","15","24","30"],title="FPS cap"))
        write_game(root/"games"/(game+".toml"),cfg)
        return True
    else:
        screen("Video files",game)
        paths = media_files(folder)
        if shutil.which("objdump"):
            print("API hints",", ".join(sorted(imports(game) & MEDIA_DLLS)) or "Unknown or loaded dynamically")
        require(paths,"No standalone videos. Test packed videos with auto-detect and in-game playback")
        choices = {repr(str(p.relative_to(folder))):p for p in paths}
        path = choices[choose(list(choices),title="Select file")]
        if option.startswith("SSH"):
            run(os.environ["LOLI_BIN"],"terminal","--size",cfg["size"],"--","ffplay",
                "-loglevel","error","-fs","-an","-exitonkeydown","-autoexit","-protocol_whitelist","file",path,timeout=3600)
        elif option.startswith("Check"):
            preflight(folder,[path],{},True)
        else:
            print("Copy the whole game and convert selected videos in the copy. Main video and audio kept. Subtitles or extra tracks may be lost.")
            print("Game size",round(game_size(folder)/1024**3,2),"GiB")
            if input("Only convert authorized standalone files. Type yes to continue ")=="yes":
                convert_game(game,path,input("New game ID ").strip())



def use_profile(game, profile):
    file = root/"games"/(game+".toml")
    cfg = config(game)
    path = selection(game)
    cwd = root/"game-cwd"/game
    old = path.readlink() if path.is_symlink() else None
    was_cwd = cwd.is_dir()
    old_mode = saved_mode(game)
    target = Path(profile["wine"]) if profile["wine"] else None
    if target:
        require(target.is_absolute() and target.is_file() and os.access(target,os.X_OK),"Runtime no longer available")
    def workdir(enabled):
        if enabled:
            cwd.mkdir(parents=True,exist_ok=True)
        elif cwd.is_dir():
            cwd.rmdir()
    change = old_mode != profile["graphics"] or (old_mode != "reset" and target != wine_for(game))
    if change:
        graphics(game,"reset")
    try:
        if not target or target != wine_for(game):
            link(path,target)
        workdir(profile["cwd"])
        if change and profile["graphics"] != "reset":
            graphics(game,profile["graphics"])
        updated = dict(cfg,compat=profile["compat"])
        if not updated["compat"]:
            del updated["compat"]
        write_game(file,updated)
    except BaseException:
        if change:
            graphics(game,"reset")
        link(path,old)
        workdir(was_cwd)
        if change and old_mode != "reset":
            graphics(game,old_mode)
        raise


def accept(game):
    report = load_report(game)
    require("best" in report and report["state"] != "Testing","Finish auto-detection first")
    require(signature(game)==report["signature"],"Game, settings or environment changed. Run auto-detect again")
    choice = report["attempts"][report["best"]-1]
    profile = choice["profile"]
    print(style(trial_name(choice["label"])),choice["result"])
    section("Recommended")
    print("Runtime   ",repr(profile["wine"]))
    print("Work dir  ",r"C:\Game" if profile["cwd"] else "Default")
    print("Graphics  ",GRAPHICS[profile["graphics"]])
    labels = dict(codepage="Code page",fonts="Font map",dlls="DLL order",requires="Libraries",video="Video",fps="FPS cap")
    for key,value in profile["compat"].items():
        print(labels.get(key,key)," ",repr(value))
    if input("Apply settings? Launching will use this game's saves. Type yes to continue ")!="yes":
        return
    require(signature(game)==report["signature"],"Settings changed. Run auto-detect again")
    require(choice["profile"] in [p for _,p in candidates(game,report["engine"],True)],
            "Recommendation expired. Run auto-detect again")
    use_profile(game,choice["profile"])
    report.update(signature=signature(game),state="Applied, verify manually")
    save_report(game,report)


def verify_game(game):
    report = load_report(game)
    require(report.get("signature")==signature(game) and "Applied" in report.get("state",""),
            "Run auto-detect and apply the current recommendation first")
    fields = ["Text language and fonts","Display and input","Save, restart and load","Video start, end and return to game","Skip video","Audio sync"]
    answers = {}
    grid([("Y","Pass"),("N","Fail"),("-","N/A"),("Enter","Not tested")],"Verification options")
    section("Verify each item")
    for i,name in enumerate(fields,1):
        key = input(style(f"[{i}/{len(fields)}]")+" "+name+" > ").strip().lower()
        require(key in ("y","n","-",""),"Invalid answer. Previous results kept")
        answers[name] = {"y":"Pass","n":"Fail","-":"N/A","":"Not tested"}[key]
    report["checks"] = answers
    report["state"] = "Applied, "+("verification failed" if "Fail" in answers.values() else
        "verification passed" if "Not tested" not in answers.values() and all(answers[n]=="Pass" for n in fields[:3])
        else "verification incomplete")
    save_report(game,report)


def reset_game(game):
    if input("Reset runtime, working directory, compatibility and video settings? Game and saves kept. Type yes to continue ")=="yes":
        use_profile(game,dict(wine=None,graphics="reset",compat={},cwd=False))
        (root/"auto"/game).unlink(missing_ok=True)
        report = load_report(game)
        if report:
            report.update(state="Reset")
            report.pop("best",None)
            save_report(game,report)


def summary(game):
    cfg = config(game)
    exe = Path(cfg["exe"])
    prefs = cfg.get("compat",{})
    engine = identify(exe) if exe.is_file() else "EXE missing"
    report = load_report(game)
    mode = saved_mode(game)
    video = prefs.get("video") or "Default"
    grid([("Engine",engine),("Graphics",GRAPHICS.get(mode,mode)),("Locale",prefs.get("codepage") or "Inherit"),
          ("Video",MEDIA.get(video,video)),("FPS cap",prefs.get("fps",30)),("Audio","On" if cfg["audio"] else "Muted")])
    state = report.get("state","Not tested")
    if report and report.get("signature") != signature(game):
        print("Trials ",style("Outdated report. Run auto-detect again","33"))
        return
    print("Trials ",style(state,"33" if state == "No working configuration found" else "1"))
    if report.get("media"):
        print("Video ",report["media"]["state"])
    if "best" in report:
        recommended = report["attempts"][report["best"]-1]
        if recommended.get("video"):
            print(style(recommended["video"]+", press L for details","33"))
    if state == "No working configuration found":
        print("Results ",results(report))
    elif "best" in report:
        print("Best ",trial_name(report["attempts"][report["best"]-1]["label"]))


RUNTIMES = [("1","Install/update"),("2","Import package"),("3","Select version"),
            ("4","Uninstall"),("5","Server tools"),("6","Check Vulkan")]
COMPAT = [("c","Auto-detect"),("y","Apply best"),("h","Verify"),
          ("l","Reports"),("f","Video and FPS"),("0","Reset settings")]


def dashboard(game, names, tools):
    screen("Runtimes" if not tools else "Compatibility",game)
    wine = selection(game)
    if not wine.is_symlink():
        wine = root/"wine-default"
    current_wine = wine.readlink() if wine.is_symlink() else Path(shutil.which("wine") or "Not found")
    if tools and current_wine.is_relative_to(store):
        current_wine = current_wine.relative_to(store).parts[0]
    compact = width() < 57
    if not compact:
        print()
    print(f"Wine  {current_wine}    Managed: {len(names)}")
    if not tools:
        if names:
            print("  ".join(names))
        if (root/"umu-run").is_symlink():
            print("UMU   ",(root/"umu-run").readlink())
    if tools:
        try:
            summary(game)
        except (OSError,ValueError,KeyError,sp.SubprocessError) as error:
            print(style("Status unavailable","33"),error)
        grid(COMPAT,"Testing and diagnostics")
        grid(tools,"Libraries and graphics")
    grid(RUNTIMES,"Runtimes")
    if not compact:
        print()
    print(style("[B]")+" Back",end="    ")


def menu(game):
    default = game == "@default"
    marker = root/"auto"/game
    first = os.environ.pop("LOLI_PAGE","")
    while True:
        names = sorted(p.parent.name for p in store.glob("*/.loli.json"))
        tools = [] if default else [
            ("7","Scan libraries"),("8","Auto-repair"),("9","Add component"),
            ("g","Graphics"),("a","Pre-launch fix "+("On" if marker.is_file() else "Off"))]
        if not first:
            dashboard(game,names,tools)
        key = first or input("Select action > ").strip().lower()
        first = ""
        if key in ("","b"):
            return
        actions = dict(RUNTIMES+tools+([] if default else COMPAT))
        screen(actions.get(key,"Runtimes"),game)
        try:
            readonly = key == "6" or (key in ("7","l") and not default)
            with contextlib.nullcontext() if readonly else exclusive():
                if key == "6":
                    vulkan()
                elif key == "7" and not default:
                    scan(game)
                elif key == "l" and not default:
                    report = display_report(game)
                    if report:
                        first = input("\n"+style("[D]")+" Raw report   Enter for menu > ").strip().lower()
                        if first != "d":
                            continue
                        screen("Raw report",game)
                        print(json.dumps(report,ensure_ascii=False,indent=2))
                elif not default and key == "c":
                    report = search(game)
                    if not report or report["state"]=="Cancelled":
                        continue
                    media = report.get("media",{})
                    best = report["attempts"][report["best"]-1] if "best" in report else {}
                    if not media.get("files") or media.get("missing") or not (
                            any(item["errors"] for item in media["files"]) or
                            best.get("video")=="Video playback issue" or
                            not best and any(a.get("video")=="Video playback issue" for a in report["attempts"])):
                        continue
                    screen("Video settings",game)
                    show_media(media)
                    automatic_copy(game)
                elif not default and key in ("y","h","0"):
                    {"y":accept,"h":verify_game,"0":reset_game}[key](game)
                    continue
                elif not default and key == "f":
                    if media_menu(game):
                        continue
                elif key == "1":
                    kind = choose(CHANNELS,title="Release channel")
                    screen("Install/update",game)
                    rows = catalog(kind)
                    versions = {f"{v}   {size/1048576:.1f} MiB": (v,url,sha,size) for v,url,sha,size in rows}
                    v,url,sha,size = versions[choose(list(versions),title=kind+" versions")]
                    install(kind, v, download(url,sha,size), sha)
                elif key == "2":
                    kind = choose(CHANNELS,title="Release channel")
                    screen("Import package",game)
                    section(kind+" offline package")
                    version = name_ok(input("Version name > ").strip())
                    path = Path(input("Absolute path to trusted package > ").strip())
                    require(path.is_absolute(), "Enter an absolute path")
                    sha = input("SHA-256 from a trusted source > ").strip().lower()
                    install(kind,version,path,sha)
                elif key == "3":
                    kinds = ({"umu"} if default else {"ge"}) | {"stable","staging","devel"}
                    choice = choose(["reset", "Wine path"] + [n for n in names if n.split("-",1)[0] in kinds],
                                    {"reset":"Reset to default"},"Available runtimes")
                    if choice == "Wine path":
                        choice = input("Absolute path to trusted Wine ").strip()
                        require(choice.startswith("/"), "Absolute path required")
                    select(game,choice)
                    continue
                elif key == "4":
                    name = choose(names,title="Installed versions")
                    if input(f"Uninstall {name}? Type yes to continue ") == "yes":
                        remove(name)
                elif key == "5":
                    packages([choose(list(PACKAGES),title="Server tools")])
                elif not default and key == "8":
                    repair(game)
                elif not default and key == "9":
                    verb = choose(RECIPES,title="Components")
                    if input(f"Accept the {verb} license and install online? Type yes to continue ") == "yes":
                        provision(game,[verb])
                        scan(game)
                elif not default and key == "g":
                    graphics(game,choose(list(GRAPHICS),GRAPHICS,"Renderer"))
                    continue
                elif not default and key == "a":
                    if marker.is_file():
                        marker.unlink()
                    elif input("Trusted games only. Allow automatic downloads of missing Wine and known dependencies before launch and accept their licenses? Type yes to enable ") == "yes":
                        marker.parent.mkdir(exist_ok=True)
                        marker.touch(exist_ok=False)
                    continue
                else:
                    print(style("Invalid option","33"))
        except SelectionCancelled:
            continue
        except KeyboardInterrupt:
            print("Cancelled")
        except BlockingIOError:
            print("Game or install task running. Try again later")
        except (OSError, ValueError, KeyError, sp.SubprocessError, tarfile.TarError) as e:
            print(style("Action failed","33"), e)
        first = input("\nEnter for menu or type a shortcut > ").strip().lower()


if __name__ == "__main__":
    try:
        configure(sys.argv[1])
        game = game_id(sys.argv[2]) if len(sys.argv) > 2 else "@default"
        if len(sys.argv) == 4:
            with exclusive():
                repair(game, Path(sys.argv[3]))
        else:
            menu(game)
    except (OSError, ValueError, KeyError, sp.SubprocessError, tarfile.TarError, EOFError, KeyboardInterrupt) as e:
        sys.exit(f"Compatibility action stopped: {e}")
