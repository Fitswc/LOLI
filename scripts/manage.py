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


ZH = os.environ.get("LOLI_UI_LANG") == "zh"


def tr(en, zh):
    return zh if ZH else en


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
    require(re.fullmatch("[0-9a-f]{64}", sha) and (size is None or size > 0), tr("Missing publisher SHA-256 or size", "缺少发布方 SHA-256 或大小"))
    final = cache / sha
    part = cache / (sha + ".part")
    if final.is_file() and digest(final) == sha:
        return final
    if size and part.exists() and part.stat().st_size > size:
        part.unlink()
    if not part.exists() or (part.stat().st_size != size if size else digest(part) != sha):
        print(tr("Downloading", "下载"), url.rsplit('/',1)[-1], f"{size/1048576:.1f} MiB" if size else "", flush=True)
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
        raise ValueError(tr("Download verification failed. Installation blocked", "下载校验失败，已拒绝安装"))
    part.replace(final)
    return final


def wine_catalog(tmp, channel):
    require(re.fullmatch("[a-z]+", distro), tr("Unknown Ubuntu codename", "无法识别 Ubuntu 代号"))
    base = f"{WINEHQ}/ubuntu"
    dist = f"{base}/dists/{distro}"
    key = tmp/"winehq.key"
    fetch(WINEHQ+"/winehq.key", key)
    run("gpg", "--batch", "--dearmor", "-o", tmp/"keys.gpg", key)
    signed = tmp/"InRelease"
    fetch(dist+"/InRelease", signed)
    proof = run("gpgv", "--keyring", tmp/"keys.gpg", "--status-fd", "1", signed, quiet=True)
    require(f"VALIDSIG {WINE_KEY} " in proof, tr("WineHQ signing key mismatch", "WineHQ 签名密钥不匹配"))
    text = signed.read_text()
    require(f"\nCodename: {distro}\n" in text, tr("WineHQ release mismatch", "WineHQ 发行版不匹配"))
    index = "main/binary-amd64/Packages.gz"
    match = re.search(r"^ ([a-f0-9]{64}) +(\d+) "+re.escape(index)+"$", text, re.M)
    require(match, tr("WineHQ package index not found", "未找到 WineHQ 软件包索引"))
    packages = tmp/"Packages.gz"
    fetch(f"{dist}/{index}", packages)
    require(digest(packages) == match[1], tr("Invalid WineHQ index", "WineHQ 索引损坏"))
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
    require(result, tr("No standalone WoW64 build for this Ubuntu release. Import Wine or use system Wine", "该 Ubuntu 版本无独立 WoW64 构建，请导入已有 Wine 或使用系统版本"))
    return result


def name_ok(name):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+~-]{0,127}", name), tr("Invalid version name", "版本名无效"))
    return name


def installed(name):
    folder = store/name_ok(name)
    require(not folder.is_symlink(), tr("Runtime folder cannot be a symlink", "运行时目录不能是符号链接"))
    data = json.loads((folder/".loli.json").read_text())
    entry = folder/data["entry"]
    require(entry.resolve(strict=True).is_relative_to(folder.resolve()), tr("Runtime path outside allowed folder", "运行时路径越界"))
    return data["channel"], entry


def link(path, target):
    require(path.is_symlink() or not path.exists(), tr(f"Refusing to overwrite existing file {path}", f"拒绝覆盖已有文件 {path}"))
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
    require(hasattr(tarfile, "data_filter"), tr("Upgrade Python for safe extraction", "请升级 Python 以安全解包"))
    if magic.startswith(b"\x28\xb5\x2f\xfd") and sys.version_info < (3,14):
        expanded = dest.parent/"expanded.tar"
        run("zstd","-d",archive,"-o",expanded,timeout=600)
        archive = expanded
    with tarfile.open(archive, "r:*") as tf:
        tf.extractall(dest, filter="data")


def install(channel, version, archive, sha):
    require(channel in CHANNELS and re.fullmatch("[0-9a-f]{64}",sha), tr("Invalid source or SHA-256", "来源或 SHA-256 无效"))
    name = name_ok(channel+"-"+version)
    target = store/name
    if target.exists():
        require(installed(name)[0] == channel and json.loads((target/".loli.json").read_text())["sha256"] == sha,
                tr("Another package uses this name. Choose a different version name", "已有同名的不同安装包，请选择另一版本名"))
        print(tr("Installed", "已安装"), name)
        return target
    require(archive.is_file() and digest(archive) == sha, tr("Package SHA-256 mismatch", "安装包 SHA-256 不匹配"))
    with tempfile.TemporaryDirectory(dir=store) as tmp:
        dest = Path(tmp)/"build"
        dest.mkdir()
        unpack(archive, dest)
        pattern = {"ge": "*/proton", "umu": "usr/bin/umu-run", "dxvk": "*/x64/dxgi.dll",
                   "vkd3d": "*/x64/d3d12.dll"}.get(channel, "**/bin/wine")
        entries = [p for p in dest.glob(pattern) if p.is_file() and p.resolve().is_relative_to(dest)]
        require(len(entries) == 1, tr(f"Package must contain exactly one {pattern}", f"安装包应只含一个 {pattern}"))
        entry = entries[0]
        if channel in ("dxvk","vkd3d"):
            entry = entry.parent.parent
        else:
            require(os.access(entry, os.X_OK), tr("Cannot run runtime", "无法执行运行时"))
            if channel == "umu":
                lib = dest/"usr/lib/python3/dist-packages"
                if sp.run(["/usr/bin/python3", "-I", "-c", "import Xlib, six"], stderr=sp.DEVNULL).returncode:
                    sp.run(["apt-get", "download", "python3-xlib", "python3-six"], cwd=tmp, check=True, timeout=180)
                    for package in Path(tmp).glob("python3-*.deb"):
                        unpack(package, dest)
                # Keep the Python launcher and its import path together outside /usr.
                run(entry, "--version", env=dict(os.environ, PYTHONPATH=str(lib), PYTHONSAFEPATH="1"))
            elif channel == "ge":
                require((entry.parent/"toolmanifest.vdf").is_file(), tr("Missing GE-Proton manifest", "GE-Proton 缺少清单"))
            else:
                run(entry, "--version", timeout=30)
        (dest/".loli.json").write_text(json.dumps(dict(channel=channel, entry=str(entry.relative_to(dest)), sha256=sha)))
        dest.rename(target)
    print(tr("Installed", "已安装"), name)
    return target


def obtain(channel, version=None):
    rows = catalog(channel, latest=version is None)
    row = next((r for r in rows if not version or r[0] == version), None)
    require(row, tr("Release not found", "没有该发行版本"))
    version, url, sha, size = row
    return install(channel, version, download(url, sha, size), sha)


def valid_game_id(value):
    return value and not value.startswith("-") and all(c.isalnum() or c in "_-" for c in value)


def game_id(value):
    require(valid_game_id(value), tr("Invalid game ID", "游戏 ID 无效"))
    return value


def selection(game):
    return root/"wine-default" if game == "@default" else root/"wine"/game_id(game)


def wine_for(game):
    for path in (selection(game), root/"wine-default"):
        if path.is_symlink():
            return path.resolve(strict=True)
    wine = shutil.which("wine")
    require(wine, tr("Install Wine and set the default version first", "请先安装 Wine 并设置默认版本"))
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
        require(not (root/"graphics"/(game+".toml")).exists(), tr("Reset graphics for this game first", "请先重置该游戏的图形后端"))
    if name == "reset":
        link(path, None)
        return
    if name.startswith("/"):
        entry = Path(name)
        require(entry.is_file() and os.access(entry, os.X_OK), tr("Select a trusted Wine executable", "需要可信的 Wine 可执行文件"))
        require(entry.resolve().name != "proton", tr("Enable UMU from the GE version list", "请通过 GE 版本列表启用 UMU"))
    else:
        kind, entry = installed(name)
        require(kind not in ("dxvk", "vkd3d"), tr("Select it in game graphics settings", "请在游戏图形设置中选择"))
        if kind == "umu":
            require(game == "@default", tr("UMU is shared. Select global scope", "UMU 启动器为共享组件，请选择全局"))
            return link(root/"umu-run", entry)
        if kind == "ge":
            require(game != "@default", tr("Select GE-Proton for a game to use a separate Proton prefix", "请为具体游戏选择 GE-Proton，独立使用 Proton Prefix"))
            if not (root/"umu-run").is_file():
                select("@default",obtain("umu").name)
            # Prime the selected Proton prefix without passing a game executable.
            prefix = root/"proton"/game
            require(not prefix.is_symlink(), tr("Refusing to write to an external prefix", "拒绝写入外部 Prefix"))
            (prefix/"home").mkdir(parents=True,exist_ok=True)
            umu, env = umu_env(entry, prefix)
            run("xvfb-run", "-a", umu, "createprefix", env=env, timeout=1800)
            require((prefix/"system.reg").is_file(), tr("Proton prefix initialization failed", "Proton Prefix 初始化失败"))
    link(path, entry)


def remove(name):
    folder = store/name_ok(name)
    kind, _ = installed(name)
    references = [root/"wine-default", root/"umu-run", *(root/"wine").glob("*")]
    if kind == "umu" and (root/"umu-run").is_symlink() and (root/"umu-run").resolve().is_relative_to(folder):
        require(not any(p.is_symlink() and p.resolve().name == "proton" for p in references),
                tr("Games still depend on UMU", "仍有游戏依赖 UMU"))
        link(root/"umu-run", None)
    for ref in references:
        require(not ref.is_symlink() or not ref.resolve().is_relative_to(folder), tr(f"Still referenced by {ref}", f"仍被 {ref} 引用"))
    for state in (root/"graphics").glob("*.toml"):
        require(name not in tomllib.loads(state.read_text())["packages"], tr(f"Still in use by {state.stem}", f"仍被 {state.stem} 使用"))
    require(folder.parent == store and not folder.is_symlink(), tr("Refusing to delete an external folder", "拒绝删除外部目录"))
    shutil.rmtree(folder)
    print(tr("Uninstalled", "已卸载"), name)


def catalog(channel, latest=False):
    require(channel in CHANNELS and platform.machine() == "x86_64", tr("Only Linux x86_64 is supported", "仅支持 Linux x86_64"))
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
                require(urlsplit(link).hostname == "github.com", tr("Invalid release source", "发布源无效"))
                result.append((release["tag_name"], link, sha[7:], asset["size"]))
                break
    require(result, tr("No verifiable build for this system", "没有匹配本机的可校验构建"))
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
    require(not prefix.is_symlink(), tr("Refusing to write to an external prefix", "拒绝写入外部 Prefix"))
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
        require((prefix/"system.reg").is_file(), tr("Prefix initialization failed", "Prefix 初始化失败"))


def vulkan(quiet=False):
    if not shutil.which("vulkaninfo"):
        if not quiet:
            print(tr("vulkaninfo missing. Auto mode uses WineD3D", "缺少 vulkaninfo，自动模式使用 WineD3D"))
        return False, False
    probe = sp.run(["vulkaninfo","--summary"], stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=20)
    text = probe.stdout.decode(errors="replace")
    devices = [line.strip() for line in text.splitlines() if "deviceName" in line or "deviceType" in line]
    if not quiet:
        print(*devices or [tr("No Vulkan device detected", "未检测到 Vulkan 设备")], sep="\n")
    ok = probe.returncode == 0 and bool(devices)
    return ok, ok and bool(re.search("PHYSICAL_DEVICE_TYPE_(DISCRETE|INTEGRATED|VIRTUAL)_GPU", text))


def restore(prefix, state):
    if not state.is_file():
        return
    files = tomllib.loads(state.read_text())["files"]
    for rel, sha in files.items():
        require(re.fullmatch(r"(system32|syswow64)/d[a-z0-9]+\.dll", rel), tr("Invalid graphics record", "图形记录无效"))
        dst = prefix/"drive_c/windows"/rel
        require(dst.parent.resolve().is_relative_to(prefix.resolve()), tr("System path outside allowed folder", "系统目录越界"))
        backup = dst.with_suffix(".dll.loli-orig")
        if dst.exists() and digest(dst) != sha:
            require(not backup.exists(), tr(f"{dst} changed externally. Check the original at {backup}", f"{dst} 被外部更改，请检查原件 {backup}"))
            continue
        if backup.exists() or backup.is_symlink():
            backup.replace(dst)
        else:
            dst.unlink(missing_ok=True)
    state.unlink()


def graphics(game, mode, trial_root=None):
    require(mode in ("auto","wined3d","dxvk","vkd3d","reset"), tr("Invalid graphics backend", "无效的图形后端"))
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
        require(available or mode == "wined3d", tr("Vulkan unavailable. Use WineD3D", "没有可用的 Vulkan，请改用 WineD3D"))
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
                require(dlls and all(re.fullmatch("d[a-z0-9]+[.]dll", p.name) for p in dlls), tr(f"Missing {arch} DLL", f"缺少 {arch} DLL"))
                for src in dlls:
                    files[dest+"/"+src.name] = src
    restore(home/"prefixes"/game, state)
    record = {"mode":"pending", "packages":packages, "files":{}}
    write_graphics(state, record)
    try:
        for rel, src in files.items():
            dst = windows/rel
            require(dst.parent.resolve().is_relative_to(prefix.resolve()), tr("System path outside allowed folder", "系统目录越界"))
            backup = dst.with_suffix(".dll.loli-orig")
            require(not backup.exists() and not backup.is_symlink(), tr(f"Backup already exists: {backup}", f"已有备份 {backup}"))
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
        print(tr("Graphics", "图形后端"), mode, tr("Proton builtin", "Proton 内置") if ge else " ".join(packages))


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
PACKAGE_LABELS = {"Trial tools":"试配工具","Base tools":"基础工具","Fonts and locale":"字体与区域","Video codecs":"视频解码","Vulkan and UMU":"Vulkan 与 UMU"} if ZH else {}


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
        require(len(seen) < 64, tr("Too many local DLL dependencies. Check manually", "本地 DLL 依赖过多，请手动检查"))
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
            missing.add(tr("Font ", "字体 ")+pair.partition("=")[2])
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
    section(tr("Dependency scan", "依赖检查结果"))
    print(tr("Libraries  ", "运行库    "), " ".join(sorted(verbs)) or tr("None", "无"))
    print(tr("Server tools", "服务器组件"), " ".join((PACKAGE_LABELS.get(k,k) for k in sorted(system))) or tr("None", "无"))
    if missing:
        print(style(tr("Review     ", "待复查    "),"33"), ", ".join(sorted(missing)))
    return verbs, system, locale


def packages(groups, locale=None):
    names = sorted({pkg for group in groups for pkg in PACKAGES[group].split()})
    print(tr("System install", "系统安装"), *names, tr("Locale", "区域"), locale or tr("Unchanged", "不变"))
    if input(tr("Install these packages with sudo? Type yes to continue ", "确认用 sudo 安装以上组件？输入 yes 继续 ")).strip() != "yes":
        return False
    run("sudo","apt-get","install","-y","--no-remove","--no-install-recommends",*names,timeout=1800)
    if locale:
        run("sudo","localedef","-i",locale,"-f","UTF-8",locale+".UTF-8")
    return True


def addon(wine, env, verb):
    version = run(wine, "--version", env=env, quiet=True)
    major = re.match(r"wine-(10|11)\.", version)
    require(major, tr("Only Wine 10 and 11 have pinned Mono/Gecko installers", "仅 Wine 10 和 11 有固定校验的 Mono/Gecko 安装包"))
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
        require(verb in RECIPES, tr("Unsupported component", "不支持该安装项"))
        print(tr("Installing", "正在安装"), verb, flush=True)
        if "PROTONPATH" in env:
            require(verb not in ("mono","gecko"), tr("Use the components bundled with Proton", "请使用 Proton 配套组件"))
            run("xvfb-run","-a",wine,"winetricks",verb,env=env,timeout=1800)
        elif verb in ("mono","gecko"):
            addon(wine, env, verb)
        else:
            run("xvfb-run","-a","winetricks","-q",verb,env=env,timeout=1800)


def repair(game, exe=None):
    automatic = exe is not None
    if not selection(game).is_symlink() and not (root/"wine-default").is_symlink() and not shutil.which("wine"):
        if not automatic and input(tr("Wine not found. Type yes to install WineHQ stable ", "未找到 Wine。输入 yes 自动安装 WineHQ stable ")) != "yes":
            return
        select(game,obtain("stable").name)
    verbs, system, locale = scan(game, exe)
    if system and not automatic and packages(system, locale):
        verbs, system, _ = scan(game, exe)
    require("Base tools" not in system, tr("Install base tools in menu V first", "请先在 V 菜单安装基础工具"))
    if not automatic and input(tr("Allow downloads for a trusted prefix and accept these licenses? Type yes to continue ", "允许联网准备可信 Prefix 并接受以上组件许可？输入 yes 继续 ")) != "yes":
        return
    provision(game, verbs)
    remaining, _, _ = scan(game, exe)
    require(not remaining, tr("Components still missing after repair. Check the installation log", "修复后仍缺少组件，请检查安装日志"))


def configure(path, create=True):
    global root, store, cache, distro
    os.umask(0o077)
    root = Path(path).resolve()
    if not create:
        require(Path(path).absolute()==root,tr("Refusing linked data directory","拒绝使用链接数据目录"))
    store, cache = root/"runtimes", root/"cache"
    for folder in (store, cache):
        require(not folder.is_symlink(), tr("External runtime or cache folders are not allowed", "拒绝使用外部运行时或缓存目录"))
        if create:
            folder.mkdir(parents=True, exist_ok=True)
    info = platform.freedesktop_os_release()
    distro = info.get("UBUNTU_CODENAME", info.get("VERSION_CODENAME",""))


@contextlib.contextmanager
def exclusive():
    store.mkdir(parents=True,exist_ok=True)
    fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        games = root/"games"
        games.mkdir(exist_ok=True)
        lock = os.open(games, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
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
    print(clear + style("LOLI") + "  /  " + title + "  /  " + style(tr("Global", "全局") if game == "@default" else game,"1"))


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


GRAPHICS = {"auto":tr("Auto", "自动"),"wined3d":"WineD3D","dxvk":"DXVK","vkd3d":"VKD3D","reset":tr("Default", "默认")}
MEDIA = {"builtin":tr("Builtin codecs", "内置解码"),"software":tr("Software", "软件解码"),"native":tr("Prefer native", "原生优先")}


class SelectionCancelled(Exception):
    pass


def choose(items, labels=None, title=tr("Select item", "选择项目")):
    require(items,tr("No items available", "没有可选项目"))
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
            grid([("N",tr("Next page", "下一页")),("P",tr("Previous page", "上一页"))],tr("Pages", "翻页"))
        item = input(tr("\nEnter number, Enter to cancel > ", "\n输入编号，回车取消 > ")).strip().lower()
        if not item:
            raise SelectionCancelled
        if item in ("n","p") and pages > 1:
            page = (page+(1 if item=="n" else -1)) % pages
            if interactive():
                print("\033[2J\033[H"+style("LOLI")+"  /  "+title)
            continue
        require(item.isdecimal() and 1 <= int(item) <= len(items), tr("Invalid number", "编号无效"))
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
            require(count <= 100000, tr("Over 100,000 entries. Select a separate game folder", "游戏目录超过十万项，请选择独立游戏目录"))
            p = Path(parent)/name
            require(not p.is_symlink(), tr("Trials and transcoding do not follow symlinks in game folders", "自动试配和转码不跟随游戏目录内的符号链接"))
            if not p.is_dir():
                require(p.is_file(), tr("Special file found. Copy stopped", "发现特殊文件，已停止复制"))
                yield p


def raise_io(error):
    raise error


def game_size(folder):
    require(folder not in (Path("/"), Path.home()) and not root.is_relative_to(folder),
            tr("Select a separate game folder to avoid copying the data folder recursively", "请选择独立的游戏目录，避免递归复制数据目录"))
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
        require(not origin.is_symlink(), tr("Refusing to copy an external prefix", "拒绝复制外部 Prefix"))
        copy_tree(origin,prefix)
        require(not any(p.is_symlink() for p in (prefix/"drive_c",prefix/"drive_c/windows",prefix/"home")),
                tr("Refusing to write outside the prefix via symlink", "拒绝通过 Prefix 符号链接写入外部目录"))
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
            raise ValueError(tr("DXVK trials require an initialized Wine prefix", "DXVK 试配需要已初始化的 Wine Prefix"))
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
                    raise ValueError(tr("Trial service timed out", "测试服务超时"))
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


# Only translate presentation fields. Reports, checks and profiles keep stable values.
STATUS_ZH = {en:zh for zh,en in LEGACY_STATUS.items()}


def status_text(value):
    if ZH and value.startswith("Install failed: "):
        return "安装失败 "+value.removeprefix("Install failed: ")
    return STATUS_ZH.get(value,value) if ZH else value


def trial_name(label):
    suffix = " (after repair)"
    if label.endswith(suffix):
        label = label.removesuffix(suffix)
        suffix = tr(suffix,"（修复后重试）")
    else:
        suffix = ""
    if label.endswith(" working directory"):
        return status_text(label.removesuffix(" working directory"))+tr(" working directory"," 工作目录")+suffix
    return MEDIA.get(label.removeprefix("Media "),status_text(label))+suffix


def results(report):
    counts = Counter(item["result"] for item in report["attempts"])
    return "   ".join(f"{status_text(result)} x {count}" for result,count in counts.most_common())


def attempts(report):
    rows = report["attempts"]
    if not rows:
        print(tr("Waiting for first result", "等待首个结果"))
        return
    pad = max(cells(trial_name(item["label"])) for item in rows)
    for i,item in enumerate(rows,1):
        name = trial_name(item["label"])
        mark = "*" if i == report.get("best") else " "
        detail = status_text(item["result"])
        if item.get("startup") == "Game failed to start":
            detail = tr("Game failed to start / ", "游戏未能启动 / ")+detail
        if item.get("dlls") and "!video" not in item["dlls"]:
            detail += tr("  Missing DLL ", "  缺失 DLL ")+" ".join(item["dlls"])
        if item.get("service_exit"):
            detail += tr(f"  Service exit {item['service_exit']}", f"  服务退出码 {item['service_exit']}")
        if item.get("video"):
            detail += "  "+status_text(item["video"])
        if item.get("input"):
            detail += "  "+status_text(item["input"])
        if item.get("audio"):
            detail += tr("  Audio ", "  音频 ")+status_text(item["audio"])
        print(f"{mark}{i:2}  {name}"+" "*(pad-cells(name)+2)+detail)


def display_report(game):
    report = load_report(game)
    if report:
        print(style(status_text(report["state"]),"1")," ",results(report))
        if report.get("media"):
            section(tr("Video preflight", "视频预检"))
            show_media(report["media"])
        if report.get("repair"):
            print(tr("Component repair", "组件修复"),status_text(report["repair"]))
        section(tr("Trials and results", "方案与结果"))
        attempts(report)
        warnings = list(dict.fromkeys(line for a in report["attempts"] for line in a.get("media_errors",[])))
        if warnings:
            section(tr("Wine video log / D for full report", "Wine 视频日志 / D 查看完整记录"))
            for line in warnings[:4]:
                print(repr(line[:240]))
        if "best" in report:
            print(tr("* Recommended", "* 推荐配置"))
        if report.get("checks"):
            section(tr("Verify", "人工验收"))
        for name,state in report.get("checks",{}).items():
            print(status_text(name)," ",status_text(state))
    else:
        print(tr("No trials recorded", "没有试配记录"))
    log = root/"errors"/game
    if log.exists():
        section(tr("Last run", "上次运行"))
        print(repr(log.read_text()[:4096]) or tr("None", "无"))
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
        print(status_text(report["repair"]))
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
    require(not missing,tr("Install trial tools with option 5: ", "请在 5 安装试配工具 ")+" ".join(missing))
    size = game_size(exe.parent)
    prefix_bytes = max([int(run("du","-sb",p,quiet=True).split()[0])
                        for p in (root/"prefixes"/game,root/"proton"/game) if p.is_dir()] or [0])
    peak = size+max(prefix_bytes,2*1024**3)+512*1024**2
    work = Path.home()/".cache"
    work.mkdir(exist_ok=True)
    require(not work.resolve().is_relative_to(exe.parent),tr("Cannot create trial copy inside game folder", "不能在游戏目录中创建测试副本"))
    print(tr("Detected engine", "识别特征"),status_text(engine),tr(f"  Estimated space per trial: {peak/1024**3:.2f} GiB", f"  单次预计预留 {peak/1024**3:.2f} GiB"))
    require(shutil.disk_usage(work).free >= peak,tr("Insufficient space for trials", "测试空间不足"))
    paths = media_files(exe.parent)
    video = bool(paths) or bool(imports(game) & MEDIA_DLLS)
    report = dict(engine=engine,attempts=[],state="Testing")
    index = 0
    expanded = False
    def progress():
        screen(tr("Auto-detect", "自动寻找配置"),game)
        if not index:
            print(tr("Checking media files:", "正在验证音视频，文件数"),len(paths),flush=True)
            return
        print(f"\n{style(f'[{index}/{len(profiles)}]')}  {tr('Testing','正在试配')}  {trial_name(label)}\n")
        if report.get("media"):
            print(tr("Preflight", "预检"),status_text(report["media"]["state"]))
        if expanded:
            attempts(report)
        elif report["attempts"]:
            print(results(report))
        else:
            print(tr("Waiting for first result", "等待首个结果"))
        print(tr("\nUp to 50 seconds per run", "\n每次运行最多 50 秒"))
        print(style("[C]"),tr("Cancel  ", "取消  "),style("[L]"), tr("Hide details", "收起明细") if expanded else tr("Show details", "本轮明细"), tr("  Press Enter to confirm", "  按回车确认"),flush=True)

    if poll is None:
        if input(tr("Test a temporary copy and send Enter to the game. Trusted games only. Type yes to start ", "使用临时副本试配并发送回车，仅限可信游戏。输入 yes 开始 ")) != "yes":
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
    print(tr("C + Enter cancels. L + Enter toggles details. Up to 50 seconds per run", "C 回车取消   L 回车查看本轮明细   每次运行最多 50 秒"),flush=True)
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
                print(*(status_text(outcome.get(key,"")) for key in ("result","input","audio")),flush=True)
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
        print(status_text(report["state"]))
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
    require(not proc.returncode,proc.stderr[:1024].decode(errors="replace") or tr("ffprobe cannot read file", "ffprobe 无法读取文件"))
    info = json.loads(proc.stdout)
    if not any(s["codec_type"]=="video" for s in info.get("streams",[])):
        if allow_audio and any(s["codec_type"]=="audio" for s in info.get("streams",[])):
            return None
        raise ValueError(tr("No readable video track", "文件没有可读视频轨"))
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
                require(time.monotonic()<until,backend+tr(" decode timeout", " 解码超时"))
                time.sleep(0.15)
        finally:
            if proc.poll() is None:
                proc.kill()
        log.seek(0)
        detail = log.read(2048).decode(errors="replace").strip()
        require(not proc.returncode and not (backend=="FFmpeg" and detail),
                detail or tr(f"{backend} exited with {proc.returncode}", f"{backend} 退出码 {proc.returncode}"))


def inspect_media(folder, paths, poll=None):
    gaps = decoder_gaps()
    result = dict(missing=gaps,files=[],state="No standalone videos")
    if gaps:
        print(tr("Missing tools", "缺少组件")," ".join(gaps),flush=True)
    for i,path in enumerate(paths,1):
        item = dict(path=str(path.relative_to(folder)),errors={})
        print(tr(f"[{i}/{len(paths)}] Checking media", f"[{i}/{len(paths)}] 验证音视频"),repr(item["path"]),flush=True)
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
    print(tr("Preflight", "预检"),status_text(media["state"]))
    if media["missing"]:
        print(tr("Missing tools", "缺少组件")," ".join(media["missing"]))
    for item in media["files"]:
        print(repr(item["path"]),item.get("format","")," / ".join(item.get("codecs",[])))
        if not item["errors"]:
            print(tr("  FFmpeg and GStreamer both decoded to the end", "  FFmpeg、GStreamer 均解码到结尾"))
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
    require(fmt in ("asf","mpeg","webm","avi","mov","mp4","matroska","flv"),tr("Unsupported for transcoding: ", "暂不支持转码 ")+fmt)
    output = work/("converted."+fmt)
    print(tr("Transcode", "转码"),repr(path.name),fmt,video,audio,flush=True)
    run("ffmpeg","-nostdin","-n","-xerror","-loglevel","error","-protocol_whitelist","file",
        "-i",path,"-map","0:v:0","-map","0:a?","-vf","pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v",video,"-pix_fmt","yuv420p","-b:v","4M","-c:a",audio,"-ac","2",
        "-af","aresample=async=1,asetpts=STARTPTS+N/SR/TB",
        "-f",fmt,"-fs",str(cap),output,timeout=3600)
    require(output.stat().st_size < cap,tr("Transcoding size limit exceeded", "超过转码大小限制"))
    result = media_info(output)
    for obj in (info,result):
        require("duration" in obj["format"],tr("Unknown duration. Cannot verify transcoding", "时长未知，无法验证转码是否完整"))
    require(abs(float(result["format"]["duration"])-float(info["format"]["duration"])) < 0.5,
            tr("Duration mismatch after transcoding", "转码前后时长不符"))
    def tracks(meta):
        return sum(s["codec_type"]=="audio" for s in meta["streams"])
    require(tracks(info)==tracks(result),tr("Audio track count changed after transcoding", "转码前后音轨数量不符"))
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
            tr("Use a new game ID", "请使用全新游戏 ID"))
    size = game_size(folder)
    paths = media_files(folder)
    if path is not None:
        require(path in paths,tr("Only standalone game videos are allowed", "只允许独立游戏视频文件"))
        paths = [path]
    jobs = []
    for source in paths:
        info = media_info(source,allow_audio=path is None)
        if info:
            jobs.append((source,info,max(source.stat().st_size*4,256*1024**2)))
    require(jobs,tr("No standalone videos to convert", "未发现可转换的独立视频"))
    copies = root/"copies"
    copies.mkdir(exist_ok=True)
    require(not copies.is_symlink() and not copies.resolve().is_relative_to(folder),tr("Invalid copy folder", "副本目录异常"))
    # Bound expansion for low bitrate sources and keep disk space for the prefix.
    peak = size+sum(cap for _,_,cap in jobs)+2*1024**3
    require(shutil.disk_usage(copies).free > peak,tr("Insufficient space for transcoded copy", "转码副本空间不足"))
    print(tr(f"Videos: {len(jobs)}. Estimated space including runtime: {peak/1024**3:.2f} GiB", f"视频 {len(jobs)} 个，含运行空间预计预留 {peak/1024**3:.2f} GiB"),flush=True)
    with tempfile.TemporaryDirectory(dir=copies) as tmp:
        copy = Path(tmp)/"game"
        copy_tree(folder,copy)
        for source,info,cap in jobs:
            dst = copy/source.relative_to(folder)
            require(dst.resolve(strict=True).is_relative_to(copy) and dst.is_file(),tr("Invalid file in copy", "副本文件异常"))
            transcode(dst,info,Path(tmp),cap).replace(dst)
        target = copies/new_id
        require(not target.exists() and not target.is_symlink(), tr("Destination copy already exists", "目标副本已存在"))
        copy.rename(target)
        try:
            write_game(config_path,dict(cfg,exe=str(target/exe.name)))
        except BaseException:
            target.rename(copy)
            raise
    print(tr("Created separate copy", "已建立独立副本"),new_id,target)


def automatic_copy(game):
    print(tr("Transcode all standalone videos in a new copy. Originals kept. Subtitles or extra tracks may be lost.", "将所有独立视频转码至新游戏副本，保留原件。字幕或附加轨可能丢失。"))
    new_id = game+"-video"
    if (root/"games"/(new_id+".toml")).exists():
        new_id = game_id(input(tr(f"{new_id} exists. Enter a new game ID > ", f"{new_id} 已存在，请输入新游戏 ID > ")).strip())
    if input(tr(f"Only convert authorized files. Type yes to create {new_id} > ", f"仅限有权转换的文件，输入 yes 创建 {new_id} > "))!="yes":
        return
    if any(not shutil.which(tool) for tool in ("ffmpeg","ffprobe","gst-launch-1.0")):
        if not packages(["Video codecs"]):
            return
    convert_game(game,None,new_id)
    if input(tr("Type yes to auto-detect settings for the copy, Enter to go back > ", "输入 yes 对新副本自动寻找配置，回车返回 > "))=="yes":
        report = search(new_id)
        if report:
            display_report(new_id)


def media_menu(game):
    cfg = config(game)
    folder = Path(cfg["exe"]).resolve().parent
    options = {
        "Check codecs": "检查视频与解码器",
        "Media backend": "多媒体后端",
        "SSH frame rate": "SSH 帧率",
        "Transcode copy": "转码为独立游戏副本",
        "Install codecs": "安装解码工具",
        "Silent SSH previe": "undefined",
        "any key skips": "undefined",
        "Auto-copy and convert all videos": "自动生成兼容副本（全部视频）",
    }
    labels = options if ZH else {}
    option = choose(list(options),labels,tr("Video actions","视频操作"))
    if option.startswith("Install"):
        if packages(["Video codecs"]):
            print(tr("Installed. Check videos again", "已安装，请重新检查视频"))
    elif option.startswith("Auto"):
        automatic_copy(game)
    elif option in ("Media backend","SSH frame rate"):
        screen(labels.get(option,option),game)
        prefs = cfg.setdefault("compat",{})
        if option=="Media backend":
            prefs["video"] = choose(["",*MEDIA],{"":tr("Default","默认"),**MEDIA},tr("Decoder","解码方式"))
        else:
            prefs["fps"] = int(choose(["10","15","24","30"],title=tr("FPS cap", "帧率上限")))
        write_game(root/"games"/(game+".toml"),cfg)
        return True
    else:
        screen(tr("Video files", "视频文件"),game)
        paths = media_files(folder)
        if shutil.which("objdump"):
            print(tr("API hints", "接口线索"),", ".join(sorted(imports(game) & MEDIA_DLLS)) or tr("Unknown or loaded dynamically", "未知或动态加载"))
        require(paths,tr("No standalone videos. Test packed videos with auto-detect and in-game playback", "未发现独立视频。封包内的视频请通过试配和游戏内播放验收"))
        choices = {repr(str(p.relative_to(folder))):p for p in paths}
        path = choices[choose(list(choices),title=tr("Select file", "选择文件"))]
        if option.startswith("SSH"):
            run(os.environ["LOLI_BIN"],"terminal","--size",cfg["size"],"--","ffplay",
                "-loglevel","error","-fs","-an","-exitonkeydown","-autoexit","-protocol_whitelist","file",path,timeout=3600)
        elif option.startswith("Check"):
            preflight(folder,[path],{},True)
        else:
            print(tr("Copy the whole game and convert selected videos in the copy. Main video and audio kept. Subtitles or extra tracks may be lost.", "将复制整个游戏并替换副本内的选定视频。保留主视频和音轨，可能丢失字幕或附加轨道。"))
            print(tr("Game size", "游戏大小"),round(game_size(folder)/1024**3,2),"GiB")
            if input(tr("Only convert authorized standalone files. Type yes to continue ", "仅限有权转换的独立文件，输入 yes 继续 "))=="yes":
                convert_game(game,path,input(tr("New game ID ", "新游戏 ID ")).strip())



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
        require(target.is_absolute() and target.is_file() and os.access(target,os.X_OK),tr("Runtime no longer available", "运行时已失效"))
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
    require("best" in report and report["state"] != "Testing",tr("Finish auto-detection first", "请先完成试配"))
    require(signature(game)==report["signature"],tr("Game, settings or environment changed. Run auto-detect again", "游戏、配置或环境已变，请重新试配"))
    choice = report["attempts"][report["best"]-1]
    profile = choice["profile"]
    print(style(trial_name(choice["label"])),status_text(choice["result"]))
    section(tr("Recommended", "推荐配置"))
    print(tr("Runtime   ", "运行时   "),repr(profile["wine"]))
    print(tr("Work dir  ", "工作目录 "),r"C:\Game" if profile["cwd"] else tr("Default", "默认"))
    print(tr("Graphics  ", "图形后端 "),GRAPHICS[profile["graphics"]])
    labels = dict(codepage=tr("Code page", "代码页"),fonts=tr("Font map", "字体映射"),dlls=tr("DLL order", "DLL 顺序"),requires=tr("Libraries", "依赖"),video=tr("Video", "视频"),fps=tr("FPS cap", "帧率"))
    for key,value in profile["compat"].items():
        print(labels.get(key,key)," ",repr(value))
    if input(tr("Apply settings? Launching will use this game's saves. Type yes to continue ", "应用此配置？正式启动将使用本游戏的存档，输入 yes 继续 "))!="yes":
        return
    require(signature(game)==report["signature"],tr("Settings changed. Run auto-detect again", "配置已变，请重新试配"))
    require(choice["profile"] in [p for _,p in candidates(game,report["engine"],True)],
            tr("Recommendation expired. Run auto-detect again", "推荐项失效，请重新试配"))
    use_profile(game,choice["profile"])
    report.update(signature=signature(game),state="Applied, verify manually")
    save_report(game,report)


def verify_game(game):
    report = load_report(game)
    require(report.get("signature")==signature(game) and "Applied" in report.get("state",""),
            tr("Run auto-detect and apply the current recommendation first", "请先试配并应用当前版本的配置"))
    fields = ["Text language and fonts","Display and input","Save, restart and load","Video start, end and return to game","Skip video","Audio sync"]
    answers = {}
    grid([("Y",tr("Pass", "通过")),("N",tr("Fail", "失败")),("-",tr("N/A", "不适用")),(tr("Enter", "回车"),tr("Not tested", "未试配"))],tr("Verification options", "验收选项"))
    section(tr("Verify each item", "逐项确认"))
    for i,name in enumerate(fields,1):
        key = input(style(f"[{i}/{len(fields)}]")+" "+status_text(name)+" > ").strip().lower()
        require(key in ("y","n","-",""),tr("Invalid answer. Previous results kept", "无效答案，未更改原记录"))
        answers[name] = {"y":"Pass","n":"Fail","-":"N/A","":"Not tested"}[key]
    report["checks"] = answers
    report["state"] = "Applied, "+("verification failed" if "Fail" in answers.values() else
        "verification passed" if "Not tested" not in answers.values() and all(answers[n]=="Pass" for n in fields[:3])
        else "verification incomplete")
    save_report(game,report)


def reset_game(game):
    if input(tr("Reset runtime, working directory, compatibility and video settings? Game and saves kept. Type yes to continue ", "恢复默认运行时、工作目录、兼容和视频设置，保留游戏和存档。输入 yes 继续 "))=="yes":
        use_profile(game,dict(wine=None,graphics="reset",compat={},cwd=False))
        (root/"auto"/game).unlink(missing_ok=True)
        report = load_report(game)
        if report:
            report.update(state="Reset")
            report.pop("best",None)
            save_report(game,report)


PREFIX_KINDS = {"wine":"prefixes", "proton":"proton"}


def prefix_paths(game=None):
    paths = {}
    for kind,folder in PREFIX_KINDS.items():
        parent = root/folder
        require(not parent.is_symlink(),tr("Unsafe prefix folder","运行环境目录不安全"))
        if not parent.exists():
            continue
        for p in [parent/game] if game else sorted(parent.iterdir()):
            if p.is_symlink():
                require(not game,tr("Refusing to delete a linked prefix","拒绝删除链接形式的运行环境"))
                continue
            if p.is_dir() and valid_game_id(p.name):
                paths[(p.name,kind)] = p
    return paths


def prefix_busy():
    if not store.exists():
        return False
    fd = os.open(store,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def prefix_info(kind, path):
    size = int(run("du","-sx","-B1","--",path,quiet=True).split()[0])
    print(f"{path.name}  {kind.title()}  {size/1024**2:.2f} MiB  {path}")


def check_prefix(path):
    require(path.resolve(strict=True)==path and path.is_dir() and shutil.rmtree.avoids_symlink_attacks,
            tr("Unsafe prefix path","运行环境路径不安全"))
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount = re.sub(r"\\([0-7]{3})",lambda m:chr(int(m[1],8)),line.split()[4])
        require(not Path(mount).is_relative_to(path),tr("Mounted folder in prefix","环境内存在挂载目录"))
    game_dir = path/"drive_c/Game"
    require(not game_dir.exists() or (game_dir.is_symlink() and not game_dir.resolve().is_relative_to(path)),
            tr("Real game folder inside prefix. Move it first.","环境内有游戏原件，请先移出"))
    for entry in (root/"games").glob("*.toml"):
        require(entry.is_file() and not entry.is_symlink(),tr("Unsafe game config","游戏配置路径不安全"))
        exe = Path(tomllib.loads(entry.read_text())["exe"])
        require(not exe.is_relative_to(path) and not exe.resolve().is_relative_to(path),
                tr("Registered game inside prefix. Move it first.","环境内有已登记的游戏，请先移出"))
    meta = path.stat()
    return meta.st_dev,meta.st_ino,meta.st_ctime_ns


def check_open_files(path):
    # Wine started outside LOLI does not take our runtime lock.
    base = str(path)
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            for link in (proc/"cwd", proc/"exe", *(proc/"fd").iterdir()):
                try:
                    target = os.readlink(link)
                except FileNotFoundError:
                    continue
                require(target != base and not target.startswith(base+"/"),
                        tr("Prefix in use. Close programs using it first.","运行环境正在使用，请先关闭相关程序。"))
        except (ProcessLookupError,FileNotFoundError,PermissionError):
            continue


def delete_prefix(game, kind=None, dry_run=False):
    paths = prefix_paths(game)
    require(paths,tr("No prefix found","没有运行环境"))
    if not kind:
        require(len(paths)==1,tr("Both prefixes exist. Specify --wine or --proton",
                                 "存在两套环境，请指定 --wine 或 --proton"))
        kind = next(iter(paths))[1]
    require((game,kind) in paths,tr("Selected prefix not found","所选运行环境不存在"))
    path = paths[game,kind]
    require(not (root/"games").is_symlink(),tr("Unsafe games directory","游戏登记目录不安全"))
    identity = check_prefix(path)
    prefix_info(kind,path)
    print(tr("Deletes this prefix, installed components and ALL saves inside it.",
             "将永久删除此运行环境、已装组件及环境内的全部存档。"))
    print(tr("Keeps external game files, registration, shared runtimes and other prefixes.",
             "保留外部游戏文件、游戏登记、共享运行时及其他环境。"))
    if dry_run:
        print(tr("Preview only. Nothing deleted.","仅预览，未删除。"))
        return
    require(not prefix_busy(),tr("Game or runtime manager is busy","游戏或运行时管理正在使用"))
    if input(tr(f"Type {game} to delete, Enter cancels > ",f"输入 {game} 确认删除，回车取消 > ")) != game:
        print(tr("Cancelled","已取消"))
        return
    with exclusive():
        require(identity==check_prefix(path),tr("Prefix changed. Cancelled.","运行环境已变化，取消删除。"))
        check_open_files(path)
        runner = selection(game)
        ge = runner.is_symlink() and runner.readlink().name=="proton"
        state = root/"graphics"/(game+".toml")
        report = report_path(game)
        for p in (state,report):
            require(not p.parent.is_symlink() and not p.is_symlink() and (not p.exists() or p.is_file()),
                    tr("Unsafe metadata path","运行环境记录路径不安全"))
        # Keep diagnostic history but invalidate recommendations for the deleted environment.
        data = json.loads(report.read_text()) if report.is_file() else None
        if data is not None:
            require(isinstance(data,dict),tr("Invalid report","诊断记录无效"))
            data.update(signature="",state="Reset")
            data.pop("best",None)
        parent = os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            target = os.stat(game,dir_fd=parent,follow_symlinks=False)
            require((target.st_dev,target.st_ino,target.st_ctime_ns)==identity,tr("Prefix changed. Cancelled.","运行环境已变化，取消删除。"))
            shutil.rmtree(game,dir_fd=parent)
        finally:
            os.close(parent)
        if ge == (kind=="proton"):
            state.unlink(missing_ok=True)
        if data is not None:
            save_report(game,data)
    print(tr("Prefix deleted","运行环境已删除"))


def prefix_menu(game):
    if game=="@default":
        screen(tr("Environments","运行环境"),game)
        paths = prefix_paths()
        if not paths:
            print(tr("No prefixes","暂无运行环境"))
            input(tr("Enter to return > ","回车返回 > "))
            return
        for (_,kind),path in paths.items():
            prefix_info(kind,path)
        game = choose(sorted({key[0] for key in paths}),title=tr("Select game","选择游戏"))
    while True:
        screen(tr("Environment","运行环境"),game)
        paths = prefix_paths(game)
        for (_,kind),path in paths.items():
            prefix_info(kind,path)
        if not paths:
            print(tr("No prefix. Launch to create one.","尚无运行环境，启动游戏时创建。"))
        print(tr("Manager busy","环境管理忙碌") if prefix_busy() else tr("Manager idle","环境管理空闲"))
        if paths:
            print(tr("[1] Preview deletion","[1] 查看删除范围"))
        registered = (root/"games"/(game+".toml")).is_file()
        if registered:
            print(tr("[2] Repair selected runtime dependencies","[2] 修复当前运行时依赖"))
        if paths:
            section(tr("Danger zone","危险操作"))
            print(tr("[D] Delete prefix and saves inside","[D] 删除环境及其中存档"))
        key = input(tr("[B] Back > ","[B] 返回 > ")).strip().lower()
        if key in ("","b"):
            return
        try:
            if key in ("1","d") and paths:
                kind = choose([k for _,k in paths],title=tr("Select prefix","选择运行环境")) if len(paths)>1 else next(iter(paths))[1]
                delete_prefix(game,kind,dry_run=key=="1")
            elif key=="2" and registered:
                with exclusive():
                    cache.mkdir(exist_ok=True)
                    repair(game)
            else:
                print(tr("Invalid option","无效选项"))
        except SelectionCancelled:
            continue
        except (OSError,ValueError,KeyError,sp.SubprocessError) as e:
            print(tr("Action failed","操作未完成"),e)
        input(tr("Enter to return > ","回车返回 > "))


def summary(game):
    cfg = config(game)
    exe = Path(cfg["exe"])
    prefs = cfg.get("compat",{})
    engine = identify(exe) if exe.is_file() else tr("EXE missing", "程序缺失")
    report = load_report(game)
    mode = saved_mode(game)
    video = prefs.get("video") or tr("Default", "默认")
    grid([(tr("Engine", "特征"),status_text(engine)),(tr("Graphics", "图形"),GRAPHICS.get(mode,mode)),(tr("Locale", "区域"),prefs.get("codepage") or tr("Inherit", "继承")),
          (tr("Video", "视频"),MEDIA.get(video,video)),(tr("FPS cap", "帧率上限"),prefs.get("fps",30)),(tr("Audio", "声音"),tr("On", "开") if cfg["audio"] else tr("Muted", "静音"))])
    state = report.get("state","Not tested")
    if report and report.get("signature") != signature(game):
        print(tr("Trials ", "试配 "),style(tr("Outdated report. Run auto-detect again", "记录已过期，请重新试配"),"33"))
        return
    print(tr("Trials ", "试配 "),style(status_text(state),"33" if state == "No working configuration found" else "1"))
    if report.get("media"):
        print(tr("Video ", "解码 "),status_text(report["media"]["state"]))
    if "best" in report:
        recommended = report["attempts"][report["best"]-1]
        if recommended.get("video"):
            print(style(status_text(recommended["video"])+tr(", press L for details", "，按 L 查看"),"33"))
    if state == "No working configuration found":
        print(tr("Results ", "结果 "),results(report))
    elif "best" in report:
        print(tr("Best ", "推荐 "),trial_name(report["attempts"][report["best"]-1]["label"]))


RUNTIMES = [("1",tr("Install/update", "在线安装或更新")),("2",tr("Import package", "导入可信离线包")),("3",tr("Select version", "选择或回退版本")),
            ("4",tr("Uninstall", "卸载版本")),("5",tr("Server tools", "服务器组件")),("6",tr("Check Vulkan", "检查 Vulkan"))]
COMPAT = [("c",tr("Auto-detect", "自动寻找配置")),("y",tr("Apply best", "应用推荐")),("h",tr("Verify", "人工验收")),
          ("l",tr("Reports", "诊断记录")),("f",tr("Video and FPS", "视频与帧率")),("0",tr("Reset settings", "恢复默认配置"))]


def dashboard(game, names, tools):
    screen(tr("Runtimes", "运行时管理") if not tools else tr("Compatibility", "兼容性管理"),game)
    wine = selection(game)
    if not wine.is_symlink():
        wine = root/"wine-default"
    current_wine = wine.readlink() if wine.is_symlink() else Path(shutil.which("wine") or tr("Not found", "未找到"))
    if tools and current_wine.is_relative_to(store):
        current_wine = current_wine.relative_to(store).parts[0]
    compact = width() < 57
    if not compact:
        print()
    print(tr(f"Wine  {current_wine}    Managed: {len(names)}", f"环境  {current_wine}    托管版本 {len(names)}"))
    if not tools:
        if names:
            print("  ".join(names))
        if (root/"umu-run").is_symlink():
            print("UMU   ",(root/"umu-run").readlink())
    if tools:
        try:
            summary(game)
        except (OSError,ValueError,KeyError,sp.SubprocessError) as error:
            print(style(tr("Status unavailable", "状态不可用"),"33"),error)
        grid(COMPAT,tr("Testing and diagnostics", "试配与诊断"))
        grid(tools,tr("Libraries and graphics", "依赖与图形"))
    grid(RUNTIMES,tr("Runtimes", "运行时管理"))
    if not compact:
        print()
    print(style("[B]")+tr(" Back", " 返回"),end="    ")


def menu(game):
    default = game == "@default"
    marker = root/"auto"/game
    first = os.environ.pop("LOLI_PAGE","")
    while True:
        names = sorted(p.parent.name for p in store.glob("*/.loli.json"))
        tools = [] if default else [
            ("7",tr("Scan libraries", "扫描依赖")),("8",tr("Auto-repair", "自动修复")),("9",tr("Add component", "指定组件")),
            ("g",tr("Graphics", "图形后端")),("a",tr("Pre-launch fix ", "启动前修复 ")+(tr("On", "开") if marker.is_file() else tr("Off", "关")))]
        if not first:
            dashboard(game,names,tools)
        key = first or input(tr("Select action > ", "选择管理操作 > ")).strip().lower()
        first = ""
        if key in ("","b"):
            return
        actions = dict(RUNTIMES+tools+([] if default else COMPAT))
        screen(actions.get(key,tr("Runtimes", "运行时管理")),game)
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
                        first = input("\n"+style("[D]")+tr(" Raw report   Enter for menu > ", " 原始报告   回车返回菜单 > ")).strip().lower()
                        if first != "d":
                            continue
                        screen(tr("Raw report", "原始报告"),game)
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
                    screen(tr("Video settings", "视频兼容性"),game)
                    show_media(media)
                    automatic_copy(game)
                elif not default and key in ("y","h","0"):
                    {"y":accept,"h":verify_game,"0":reset_game}[key](game)
                    continue
                elif not default and key == "f":
                    if media_menu(game):
                        continue
                elif key == "1":
                    kind = choose(CHANNELS,title=tr("Release channel", "组件与发行渠道"))
                    screen(tr("Install/update", "在线安装或更新"),game)
                    rows = catalog(kind)
                    versions = {f"{v}   {size/1048576:.1f} MiB": (v,url,sha,size) for v,url,sha,size in rows}
                    v,url,sha,size = versions[choose(list(versions),title=kind+tr(" versions", " 可选版本"))]
                    install(kind, v, download(url,sha,size), sha)
                elif key == "2":
                    kind = choose(CHANNELS,title=tr("Release channel", "组件与发行渠道"))
                    screen(tr("Import package", "导入可信离线包"),game)
                    section(kind+tr(" offline package", " 离线包信息"))
                    version = name_ok(input(tr("Version name > ", "版本名 > ")).strip())
                    path = Path(input(tr("Absolute path to trusted package > ", "可信安装包绝对路径 > ")).strip())
                    require(path.is_absolute(), tr("Enter an absolute path", "请输入绝对路径"))
                    sha = input(tr("SHA-256 from a trusted source > ", "来自可信来源的 SHA-256 > ")).strip().lower()
                    install(kind,version,path,sha)
                elif key == "3":
                    kinds = ({"umu"} if default else {"ge"}) | {"stable","staging","devel"}
                    choice = choose(["reset", "Wine path"] + [n for n in names if n.split("-",1)[0] in kinds],
                                    {"Wine path":tr("Wine path","Wine 绝对路径"),"reset":tr("Reset to default", "恢复默认版本")},tr("Available runtimes", "可选运行时"))
                    if choice == "Wine path":
                        choice = input(tr("Absolute path to trusted Wine ", "可信 Wine 绝对路径 ")).strip()
                        require(choice.startswith("/"), tr("Absolute path required", "需要绝对路径"))
                    select(game,choice)
                    continue
                elif key == "4":
                    name = choose(names,title=tr("Installed versions", "已安装的版本"))
                    if input(tr(f"Uninstall {name}? Type yes to continue ", f"卸载 {name}？输入 yes 继续 ")) == "yes":
                        remove(name)
                elif key == "5":
                    packages([choose(list(PACKAGES),PACKAGE_LABELS,title=tr("Server tools", "服务器组件"))])
                elif not default and key == "8":
                    repair(game)
                elif not default and key == "9":
                    verb = choose(RECIPES,title=tr("Components", "依赖组件"))
                    if input(tr(f"Accept the {verb} license and install online? Type yes to continue ", f"接受 {verb} 许可并联网安装？输入 yes 继续 ")) == "yes":
                        provision(game,[verb])
                        scan(game)
                elif not default and key == "g":
                    graphics(game,choose(list(GRAPHICS),GRAPHICS,tr("Renderer", "渲染方式")))
                    continue
                elif not default and key == "a":
                    if marker.is_file():
                        marker.unlink()
                    elif input(tr("Trusted games only. Allow automatic downloads of missing Wine and known dependencies before launch and accept their licenses? Type yes to enable ", "仅用于可信游戏。允许启动前联网安装缺失的 Wine、已知依赖并接受相应许可？输入 yes 开启 ")) == "yes":
                        marker.parent.mkdir(exist_ok=True)
                        marker.touch(exist_ok=False)
                    continue
                else:
                    print(style(tr("Invalid option", "无效选项"),"33"))
        except SelectionCancelled:
            continue
        except KeyboardInterrupt:
            print(tr("Cancelled", "操作已取消"))
        except BlockingIOError:
            print(tr("Game or install task running. Try again later", "游戏或安装任务正在运行，请稍后重试"))
        except (OSError, ValueError, KeyError, sp.SubprocessError, tarfile.TarError) as e:
            print(style(tr("Action failed", "操作未完成"),"33"), e)
        first = input(tr("\nEnter for menu or type a shortcut > ", "\n回车返回菜单，或输入快捷键 > ")).strip().lower()


if __name__ == "__main__":
    try:
        prefixes = os.environ.get("LOLI_PAGE")=="prefix"
        configure(sys.argv[1],create=not prefixes)
        if prefixes and sys.argv[2:3]==["--prefix"]:
            if sys.argv[3:]==["list"]:
                for (_,kind),path in prefix_paths().items():
                    prefix_info(kind,path)
            elif len(sys.argv)>=5 and sys.argv[3]=="delete":
                flags = sys.argv[5:]
                kind = next((f[2:] for f in flags if f!="--dry-run"),None)
                delete_prefix(game_id(sys.argv[4]),kind,"--dry-run" in flags)
            else:
                sys.exit(2)
            sys.exit(0)
        game = game_id(sys.argv[2]) if len(sys.argv) > 2 else "@default"
        if prefixes:
            try:
                prefix_menu(game)
            except SelectionCancelled:
                pass
        elif len(sys.argv) == 4:
            with exclusive():
                repair(game, Path(sys.argv[3]))
        else:
            menu(game)
    except (OSError, ValueError, KeyError, sp.SubprocessError, tarfile.TarError, EOFError, KeyboardInterrupt) as e:
        sys.exit(tr(f"Compatibility action stopped: {e}", f"兼容性操作停止 {e}"))
