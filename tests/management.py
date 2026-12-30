"""Linux offline checks. The fake UMU launcher forwards the test story to system Wine."""
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import manage as m
from story import play


def reject(fn, *args):
    try:
        fn(*args)
    except (ValueError, tarfile.FilterError):
        return
    raise AssertionError(args)


def archive(name, files):
    path = home/(name+".tar")
    with tarfile.open(path, "w") as tf:
        for key, body in files.items():
            info = tarfile.TarInfo(key)
            info.mode = 0o755
            info.size = len(body)
            tf.addfile(info, io.BytesIO(body))
    return path


def add(kind, entries):
    path = archive(kind, entries)
    return m.install(kind, "test", path, m.digest(path)).name


with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    os.environ["XDG_DATA_HOME"] = tmp
    m.configure(home/"loli")
    assert "ActiveState=inactive" in subprocess.check_output(["target/debug/loli","status"], text=True)
    bad = archive("bad", {"../outside": b"bad"})
    reject(m.install,"stable","bad",bad,"0"*64)
    reject(m.install,"stable","bad",bad,m.digest(bad))
    assert not (m.store/"stable-bad").exists()
    assert not (m.store/"outside").exists()
    body = b"test data"
    sha = m.hashlib.sha256(body).hexdigest()
    part = m.cache/(sha+".part")
    def resume(url, path, continuation):
        assert path == part and continuation
        if not path.exists():
            path.write_bytes(body[:3])
            raise subprocess.CalledProcessError(28,"curl")
        assert path.read_bytes() == body[:3]
        path.write_bytes(body)
    with patch.object(m,"fetch",side_effect=resume):
        assert m.download("https://example.invalid/archive",sha,len(body)).read_bytes() == body
    reject(m.remove,"../bad")
    script = b'#!/bin/sh\nexec /usr/bin/wine "$@"\n'
    stable = add("stable", {"bin/wine":script})
    m.select("@default",stable)
    assert subprocess.check_output(["target/debug/loli","wine","story"], text=True).strip() == str(m.wine_for("story"))
    assert str(m.wine_for("story")) in subprocess.run(["target/debug/loli","doctor"],capture_output=True,text=True).stdout
    reject(m.remove,stable)
    m.select("story","/usr/bin/wine")
    assert m.wine_for("story") == Path("/usr/bin/wine").resolve()
    m.select("story","reset")
    assert m.wine_for("story") == m.store/stable/"bin/wine"
    m.select("@default","reset")
    m.remove(stable)
    assert not (m.store/stable).exists()
    assert m.recipe("msvcp140.dll") == "vcrun2022"
    assert m.recipe("vcruntime140_1.dll") == "vcrun2022"
    assert m.recipe("msvcr90.dll") == "vcrun2008"
    assert m.recipe("d3dx9_43.dll") == "d3dx9"
    assert not m.recipe("private.dll")
    (m.root/"errors").mkdir()
    (m.root/"errors/story").write_text("vcruntime140_1.dll\nprivate.dll\n")
    exe = Path("target/story.exe").resolve()
    assert "kernel32.dll" in m.imports("story",exe)
    assert m.scan("story",exe)[0] == {"vcrun2022"}
    with patch("builtins.input",return_value="no"), patch.object(m,"run") as command:
        assert not m.packages(["Base tools"])
        command.assert_not_called()
    prefix = m.root/"prefixes/story"
    folder = prefix/"drive_c/windows/system32"
    folder.mkdir(parents=True)
    (prefix/"system.reg").touch()
    original = folder/"dxgi.dll"
    original.write_bytes(b"original")
    dx = add("dxvk", {"dx/x64/dxgi.dll": b"64", "dx/x32/dxgi.dll": b"32"})
    with patch.object(m,"vulkan",return_value=(True,False)):
        m.graphics("story","auto")
        state = m.root/"graphics/story.toml"
        assert m.tomllib.loads(state.read_text())["mode"] == "wined3d"
        m.graphics("story","dxvk")
        assert original.read_bytes() == b"32"
        reject(m.remove,dx)
        original.write_bytes(b"external")
        reject(m.graphics,"story","reset")
        assert original.read_bytes() == b"external"
        original.write_bytes(b"32")
        m.graphics("story","reset")
        assert original.read_bytes() == b"original" and not state.exists()
        m.remove(dx)
    launcher = b"""#!/bin/sh
case "$1" in
    --version|createprefix) exit 0;;
esac
printf '%s\\n' "$PROTONPATH" "$UMU_RUNTIME_UPDATE" "$PROTON_USE_WINED3D" "$1" > "$WINEPREFIX/test.args"
exec /usr/bin/wine "$@"
"""
    with patch.object(m.sp,"run",return_value=subprocess.CompletedProcess([],0)):
        umu = add("umu", {"usr/bin/umu-run": launcher})
    m.select("@default",umu)
    ge = add("ge", {"GE/proton":script, "GE/toolmanifest.vdf":b"test"})
    reg = m.root/"proton/story/system.reg"
    reg.parent.mkdir(parents=True)
    reg.touch()
    with patch.object(m,"run") as run:
        m.select("story",ge)
        assert run.call_args.args[-1] == "createprefix"
    reg.unlink()
    reject(m.remove,umu)
    m.graphics("story","wined3d")
    play(tmp, [((32,48,96), b"q")])
    assert (m.root/"proton/story/test.args").read_text().splitlines() == [str(m.store/ge/"GE"),"0","1",str(exe)]
    assert original.read_bytes() == b"original"
    print("Offline management, dependency scan, graphics recovery and simulated UMU launch OK")
