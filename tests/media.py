"""Linux video diagnostics, component retry and atomic multi-file conversion."""
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0,str(Path("scripts").resolve()))
import manage as m


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    m.configure(base/"data/loli")
    folder = base/"game"
    folder.mkdir()
    exe = folder/"test.exe"
    exe.touch()
    (folder/"resources.dat").write_bytes(b"pack")
    m.write_game(m.root/"games/story.toml",dict(exe=str(exe),size="960x540",audio=False))
    source = folder/"logo.dat"
    m.run("ffmpeg","-nostdin","-loglevel","error","-f","lavfi","-i","testsrc2=s=160x96:r=25:d=1",
          "-f","lavfi","-i","anullsrc=r=48000:cl=stereo:d=1","-c:v","wmv2","-c:a","wmav2",
          "-f","asf",source)
    other = folder/"opening.bin"
    other.write_bytes(source.read_bytes())
    original = m.digest(source)
    assert m.media_files(folder)==[source,other]
    media = m.inspect_media(folder,[source])
    assert media["state"]=="Files decoded successfully",media
    m.convert_game("story",None,"video")
    copy = Path(m.config("video")["exe"]).parent
    for path in (source,other):
        assert m.digest(path)==original and m.media_info(copy/path.name)["format"]["format_name"]=="asf"
    assert (copy/"resources.dat").read_bytes()==b"pack"
    with patch.object(m,"transcode",side_effect=ValueError("bad timestamp")):
        try:
            m.convert_game("story",None,"bad")
            raise AssertionError("failed conversion was published")
        except ValueError:
            assert not m.config("bad") and not (m.root/"copies/bad").exists()
    source.write_bytes(source.read_bytes()[:48])
    broken = m.inspect_media(folder,[source])
    assert broken["state"]=="Video unplayable" and broken["files"][0]["errors"]
    warning = m.diagnose(dict(result="Display changed",frames=9),["!video err:quartz: unknown"]*2)
    assert warning["result"]=="Display changed" and len(warning["media_errors"])==1
    failure = m.diagnose(dict(result="No stable window detected"),["!video missing decoder: ASF","test.dll"])
    assert failure["startup"]=="Game failed to start" and failure["video"]=="Video playback issue"
    assert failure["dlls"]==["test.dll"]
    with patch.object(m,"decode",side_effect=[None,ValueError("missing decoder")]):
        assert m.inspect_media(folder,[other])["state"]=="Video playback issue"
    missing = dict(missing=["asfdemux"],state="Video unplayable",files=[])
    with patch.object(m,"inspect_media",side_effect=[missing,media]) as check, \
         patch.object(m,"packages",return_value=True) as install, \
         patch.object(m,"candidates",return_value=[("Current settings",{})]), \
         patch.object(m,"trial",return_value=warning),patch("builtins.input",return_value="yes"):
        report = m.search("story")
        assert check.call_count==2 and install.call_count==1
        assert report["media"]==media and report["before_repair"]==missing and report["best"]==1
    with patch.object(m,"media_files",return_value=[]),patch.object(m,"imports",return_value=set()), \
         patch.object(m,"inspect_media",side_effect=[missing,media]), \
         patch.object(m,"packages",return_value=True) as install, \
         patch.object(m,"candidates",return_value=[("Current settings",{})]), \
         patch.object(m,"trial",side_effect=[failure,warning]) as trial,patch("builtins.input",return_value="yes"):
        report = m.search("story")
        assert install.call_count==1 and trial.call_count==2 and report["best"]==2
        assert report["attempts"][0]["media_errors"]==["missing decoder: ASF"]
        assert report["attempts"][0]["profile"]==report["attempts"][1]["profile"]
    with patch.object(m,"inspect_media",return_value=missing) as check, \
         patch.object(m,"packages",return_value=False):
        report = {}
        m.preflight(folder,[source],report,True)
        assert check.call_count==1 and report["media"]==missing
print("Video signatures, decode, batch conversion, rollback, warnings and repair OK")
