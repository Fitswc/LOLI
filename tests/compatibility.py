"""Linux tests using the P3 story, system Wine, grim and FFmpeg."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0,str(Path("scripts").resolve()))
import manage as m


def refused(fn,*args):
    try:
        fn(*args)
    except ValueError:
        return
    raise AssertionError(args)


with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    os.environ["LOLI_BIN"] = str(Path("target/debug/loli").resolve())
    m.configure(home/"data/loli")
    folder = home/"Game A"
    folder.mkdir()
    exe = folder/"story.exe"
    exe.touch()
    for engine,markers in zip(m.ENGINES,[["data.xp3"],["UnityPlayer.dll"],["BGI.exe"],
            ["Scene.pck","Gameexe.dat"],["Artemis.exe"],["nscript.dat"],["renpy","game"],["base.pfs"]],strict=True):
        for name in markers:
            (folder/name).touch()
        assert m.identify(exe) == engine
        for name in markers:
            (folder/name).unlink()
    assert m.identify(exe) == "Generic Wine"
    (folder/"outside").symlink_to(home)
    refused(m.game_size,folder)
    (folder/"outside").unlink()
    shutil.copyfile("target/story.exe",exe)
    cfg = dict(exe=str(exe),size="960x540",audio=False,args=["--check-game-cwd"])
    path = m.root/"games/story.toml"
    m.write_game(path,cfg)
    save = folder/"save.dat"
    save.write_bytes(b"must survive")
    prefix = m.root/"prefixes/story"
    prefix.mkdir(parents=True)
    (prefix/"original").touch()
    def cancel():
        raise KeyboardInterrupt
    assert m.search("story",cancel)["state"] == "Cancelled"
    assert m.config("story")==cfg
    with patch.object(m,"trial",return_value=dict(result="Persistent black screen")) as attempt:
        failed = m.search("story",lambda: None)
        assert "best" not in failed and 1 < attempt.call_count <= 12
    assert not m.current("story")["cwd"]
    result = m.search("story",lambda:None)
    assert result.get("best") and result["attempts"][-1]["result"]=="Display changed",result
    assert sorted(p.name for p in prefix.iterdir())==["original"]
    assert save.read_bytes()==b"must survive" and m.config("story")==cfg
    with patch("builtins.input",return_value="yes"):
        m.accept("story")
    assert m.current("story")==result["attempts"][result["best"]-1]["profile"]
    assert m.load_report("story")["signature"]==m.signature("story")
    (folder/"patch.xp3").touch()
    refused(m.accept,"story")
    with patch("builtins.input",return_value="yes"):
        m.reset_game("story")
    assert m.config("story")==cfg and not m.current("story")["cwd"]
    video = folder/"intro.mp4"
    m.run("ffmpeg","-nostdin","-v","error","-f","lavfi","-i","testsrc2=s=160x96:r=25:d=1",
          "-f","lavfi","-i","sine=frequency=440:duration=1","-c:v","mpeg4","-c:a","aac",video)
    before = m.digest(video)
    m.convert_game("story",video,"converted")
    new_exe = Path(m.config("converted")["exe"])
    converted = new_exe.parent/video.name
    assert new_exe.is_file() and converted!=video and m.digest(video)==before
    assert [s["codec_name"] for s in m.media_info(converted)["streams"]]==["h264","aac"]
    refused(m.convert_game,"story",video,"converted")
    assert save.read_bytes()==b"must survive"
    print("Engine detection, cancellation, trial isolation, versioning, recovery and media copy OK")
