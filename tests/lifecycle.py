"""Linux lifecycle regression. Optional arguments: ssh -tt loopback-host."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess as sp
import sys
import tempfile

from story import play


with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    root = home/"loli"
    game = home/"game"
    game.mkdir()
    exe = game/"story.exe"
    shutil.copyfile("target/story.exe", exe)
    (root/"games").mkdir(parents=True)
    cfg = root/"games/story.toml"
    cfg.write_text(f'exe = "{exe}"\nsize = "960x540"\naudio = false\n')
    original = cfg.read_bytes()
    wine = root/"prefixes/story"
    proton = root/"proton/story"

    def cli(*args, answer="", code=0):
        cmd = ["target/debug/loli", *args]
        if sys.argv[1:]:
            ssh = [v for v in sys.argv[1:] if v != "-tt"]
            cmd = [*ssh, f"cd {shlex.quote(os.getcwd())} && XDG_DATA_HOME={home} exec {shlex.join(cmd)}"]
        p = sp.run(cmd, env=dict(os.environ, XDG_DATA_HOME=tmp), input=answer, text=True,
                   timeout=15, capture_output=True)
        assert p.returncode == code, (args, p)
        return p.stdout+p.stderr

    delete = ("prefix", "delete", "story")
    assert "ActiveState=inactive" in cli("status")
    assert "No game running" in cli("stop")
    assert not cli("prefix","list")
    assert not (root/"cache").exists()
    assert "No prefix" in cli(*delete, "--dry-run",code=1)
    play(tmp,[],menu=[("[1] story","1\nx\nb\nb"),("Video and FPS","q")])
    title = (32,48,96)
    play(tmp,[(title,b"\x1dq")],menu=[("[1] story","1\np"), ("[S] End game","s\nn"), ("Cancelled","q")])
    assert "ActiveState=active" in cli("status")
    assert "busy" in cli(*delete,answer="story\n",code=1)
    assert (wine/"drive_c/Game").resolve() == game
    assert "Cancelled" in cli("stop",answer="\n")
    play(tmp,[],menu=[("Running  story","s\ny"), ("Game stopped: story","q")])
    assert "ActiveState=inactive" in cli("status")
    print("Wine + SSH menu: stop, cancellation and live lock OK",flush=True)

    proton.mkdir(parents=True)
    (proton/"keep").write_text("proton")
    (root/"graphics").mkdir()
    graphics = root/"graphics/story.toml"
    graphics.write_text('mode="wined3d"\npackages=[]\n[files]\n')
    (root/"reports").mkdir()
    report = root/"reports/story.json"
    report.write_text('{"state":"Testing","attempts":[],"signature":"old","best":1}')
    inventory = cli("prefix","list")
    assert "Wine" in inventory and "Proton" in inventory and "MiB" in inventory
    assert "--wine" in cli(*delete,answer="story\n",code=1)
    assert "Preview only" in cli(*delete,"--dry-run","--wine")
    assert "Cancelled" in cli(*delete,"--wine",answer="other\n")
    assert wine.is_dir() and graphics.is_file()
    assert json.loads(report.read_text())["signature"] == "old"
    play(tmp,[],menu=[("[1] story","1\nx\nb\ne\nd\n1\nstory\n\nb\nb"),("Prefix deleted","q")])
    assert not wine.exists() and not graphics.exists()
    assert (proton/"keep").read_text()=="proton" and cfg.read_bytes()==original
    assert not json.loads(report.read_text())["signature"]
    assert exe.read_bytes()==Path("target/story.exe").read_bytes()
    print("Two environments: preview, ID confirmation, selected deletion and data retention OK",flush=True)

    play(tmp,[(title,b"\x1dq")],menu=[("story","1\np"),("Running  story","q")])
    assert "Game stopped" in cli("stop",answer="y\n")
    assert "ActiveState=inactive" in cli("status") and (wine/"system.reg").is_file()
    (proton/"external").symlink_to(game)
    assert "Prefix deleted" in cli(*delete,"--proton",answer="story\n")
    assert not proton.exists() and wine.is_dir() and exe.exists()
    play(tmp,[],menu=[("story","t\ne\n"),("MiB","q")])
    print("Recreation, CLI stop, Proton directory deletion and external symlink OK",flush=True)

    other = root/"prefixes/other"
    other.symlink_to(game)
    assert "linked prefix" in cli("prefix","delete","other",answer="other\n",code=1)
    other.unlink()
    (root/"proton").rmdir()
    (root/"proton").symlink_to(home)
    assert "Unsafe" in cli(*delete,answer="story\n",code=1)
    assert exe.exists() and wine.is_dir()
    (root/"proton").unlink()
    assert cfg.read_bytes()==original
    wrong = root/"games/another.toml"
    wrong.write_text(f'exe = "{wine}/drive_c/test.exe"\n')
    assert "Registered game" in cli(*delete,answer="story\n",code=1)
    wrong.unlink()
    with (wine/"system.reg").open("rb"):
        assert "Prefix in use" in cli(*delete,answer="story\n",code=1)
    fd=os.open(root/"runtimes",os.O_RDONLY)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        assert "busy" in cli(*delete,answer="story\n",code=1)
    finally:
        os.close(fd)
    assert wine.is_dir()
    print("Outside paths and concurrent manager refused OK")
    play(tmp,[],menu=[("story","1\ne\n1\n\nb\nb"),("Preview only","q")])
    assert wine.is_dir()
