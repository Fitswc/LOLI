"""WSL: python3 -B tests/menu.py [ssh -tt loopback-host] after building story.exe."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib

from story import play


with tempfile.TemporaryDirectory() as home:
    env = dict(os.environ, XDG_DATA_HOME=home)

    def loli(*args):
        return subprocess.check_output(["target/debug/loli", *args], env=env, text=True)

    assert "ActiveState=inactive" in loli("status")
    # No game is required for diagnostics, runtime selection or program launch.
    play(home, [], menu=[
        ("Tools and help", "v\n3\n2\n/usr/bin/wine\nb"),
        ("Wine  /usr/bin/wine", "v\n3\n1\nb"),
        ("Runtimes", "t\n1\n"),
        ("systemd-run", "t\n2\n"),
        ("wireplumber", "t\n8\n"),
        ("ActiveState=inactive", "t\n9\n"),
        ("LOLI Offers Literature Anywhere", "t\n6\npre\n4\n/usr/bin/wine\n"),
        ("Settings saved", "t\n6\npre\n5\n"),
        ("Settings saved", "m\n"),
        ("No audio stream", "q"),
    ])
    assert loli("wine", "pre").strip() == "/usr/bin/wine"
    assert loli("cwd", "pre").strip() == r"C:\Game"
    play(home, [], menu=[
        ("Empty library", "t\n4\n/usr/bin/printf\n1\nresult=[%s]\nspace $HOME\n"),
        ("result=[space $HOME]", "t\n3\nxmessage\n1\n-timeout\n2\nHello\n"),
        ("loli sixel", "q"),
    ])
    folder = Path(home, "Game A's $1")
    folder.mkdir()
    exe = folder / "故事.exe"
    shutil.copyfile("target/story.exe", exe)
    title, pier = (32, 48, 96), (24, 96, 128)
    play(home, [(title, b"\r"), (pier, b"\x1dq")], menu=[
        ("Empty library", "a\n../bad"),
        ("Game IDs allow", f"a\nstory\n{exe}\n2\n1\n3\n3\n4\n/usr/bin/wine\n5\n11\n7\ng\n2\nb\np"),
        ("Running  story", "q"),
    ])
    config = Path(home, "loli/games/story.toml")
    assert tomllib.loads(config.read_text()) == dict(exe=str(exe), size="960x540", audio=False)
    assert loli("list") == "story\n"
    assert loli("wine", "story").strip() == "/usr/bin/wine"
    assert loli("cwd", "story").strip() == r"C:\Game"
    assert tomllib.loads(Path(home, "loli/graphics/story.toml").read_text())["mode"] == "wined3d"
    assert subprocess.run(["target/debug/loli", "wine", "pre", "--reset"], env=env).returncode != 0
    play(home, [(pier, b"q")], menu=[("Running  story", "r"), ("No game running", "q")])
    assert "ActiveState=inactive" in loli("status")
    play(home, [], menu=[("story","1\n11\ng\n5\nb\nb"), ("Graphics", "q")])
    assert not Path(home, "loli/graphics/story.toml").exists()

    # Inspect the real Wine process launched by the systemd worker, not just the TOML.
    wrapper = Path(home, "wine-check")
    wrapper.write_text(r"""#!/bin/sh
if [ "$1" = start ]; then
    printf '%s\n' "$@" > "$WINEPREFIX/args"
    printf '%s\n' "$LC_ALL" "$WINEDLLOVERRIDES" > "$WINEPREFIX/settings"
    /usr/bin/wine reg query 'HKCU\Software\Wine\Fonts\Replacements' /v TestAlias >> "$WINEPREFIX/settings"
    /usr/bin/wine reg query 'HKLM\System\CurrentControlSet\Control\Nls\CodePage' /v ACP >> "$WINEPREFIX/settings"
fi
exec /usr/bin/wine "$@"
""")
    wrapper.chmod(0o700)
    prefix = Path(home, "loli/prefixes/story")
    play(home, [(title, b"q")], menu=[
        ("[1] story", f"1\n4\n{wrapper}\n6\n1252\n7\nTestAlias=DejaVu Sans\n8\ndinput8=b,n\n9\ngame:故事.exe\n10\n--window\nmy $HOME\n\np"),
        ("No game running", "q"),
    ])
    evidence = (prefix / "settings").read_bytes()
    assert evidence.startswith(b"C.UTF-8\ndinput8=b,n\n") and b"DejaVu Sans" in evidence and b"1252" in evidence, evidence
    assert tomllib.loads(config.read_text())["compat"]["requires"] == "game:故事.exe"
    assert (prefix / "args").read_text().splitlines()[-2:] == ["--window", "my $HOME"]
    saved = config.read_bytes()
    play(home, [(title, b"q")], menu=[
        ("[1] story", "t\n7\n"),
        ("\r\nstory\r\n", f"t\n5\nstory\n{exe}\n1\n--once\n\n1"),
        ("No game running", "q"),
    ])
    assert (prefix / "args").read_text().splitlines()[-1] == "--once"
    assert config.read_bytes() == saved
    print("Tools: diagnostics, status, help, runtime settings, programs and game arguments OK")
    play(home, [], menu=[("[1] story", "1\n6\n--reset\n7\n--reset\n8\n--reset\n9\n--reset\nb"), ("[1] story", "q")])
    assert "compat" not in tomllib.loads(config.read_text())
    play(home, [(title, b"q")], menu=[("[1] story", "1\np"), ("No game running", "q")])
    evidence = (prefix / "settings").read_bytes()
    assert b"DejaVu Sans" not in evidence and b"dinput8" not in evidence
    play(home, [], menu=[
        ("Tools and help","c\n1\nl\nb"),
        ("No trials recorded","f\n1\n2\n3\nb"),
        ("Video  Software","1\nf\n3\n2\nb\nb"),
        ("FPS cap  15","q"),
    ])
    compat = tomllib.loads(config.read_text())["compat"]
    assert compat["fps"] == 15 and compat["video"] == "software"
    play(home, [(title, b"q")], menu=[("[1] story", "1\np"), ("No game running", "q")])
    assert b"winegstreamer=b" in (prefix / "settings").read_bytes()
    play(home, [], menu=[("story","1\n0\nyes\nb\nb"),("Reset settings","q")])
    assert not tomllib.loads(config.read_text()).get("compat")
    assert loli("wine","story").strip() == "wine"
    assert loli("cwd","story").strip() != r"C:\Game"
    print("Compatibility: region, ACP, Wine font replacement, DLL order, dependencies and reset OK")

    # A legacy Prefix knows its directory but not which EXE is the game.
    config.unlink()
    (folder / "another.exe").touch()
    play(home, [], menu=[("[1] story", "1\n2\n3\nb"), ("[1] story", "q")])
    saved = tomllib.loads(config.read_text())
    assert saved["exe"] == str(exe) and saved["audio"]
    config.write_text("invalid = [")
    play(home, [], menu=[("[1] story", "1"), ("Invalid config", "q")])
    assert config.read_text() == "invalid = ["
    print("Menu: register, settings, launch, detach, resume, legacy EXE selection and invalid TOML OK")
