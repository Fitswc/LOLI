"""Linux: python3 -B tests/management_ui.py. No game process or downloads."""
import io
import os
from pathlib import Path
import re
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path("scripts").resolve()))
import manage as m


def render(columns, commands, term="xterm-256color"):
    output = io.StringIO()
    output.isatty = lambda: True
    with patch.dict(os.environ, TERM=term, COLUMNS=str(columns), LOLI_PAGE=""), \
         patch("sys.stdout", output), patch("sys.stdin", io.StringIO(commands)):
        m.menu("story")
    return re.sub(r"\033\[[0-9;]*m", "", output.getvalue())


with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    m.configure(home/"loli")
    exe = home/"game"/"story.exe"
    exe.parent.mkdir()
    exe.touch()
    (exe.parent/"base.pfs").touch()
    (exe.parent/"intro.mp4").touch()
    m.write_game(m.root/"games/story.toml",dict(exe=str(exe),size="960x540",audio=False))
    labels = ["Current settings","PFS working directory","Chinese (SC) and DLLs","Media builtin","Media software","Media native","WineD3D"]
    clear = "\033[2J\033[H"
    with patch.object(m.shutil,"which",return_value="/usr/bin/wine"), \
         patch.object(m,"signature",return_value="current"), \
         patch.object(m,"inspect_media",return_value=dict(state="Files decoded successfully",files=[],missing=[])), \
         patch.object(m,"candidates",return_value=[(name,{}) for name in labels]), \
         patch.object(m,"trial",return_value=dict(result="Video decode error")), \
         patch.object(m.select_io,"select",side_effect=[([1],[],[])]+[([],[],[])]*6):
        run = render(80,"c\nyes\nl\nb\n")
        assert "No trials recorded" not in run and "Waiting for first result" in run
        assert "[7/7]  Testing  WineD3D" in run
        assert len(m.load_report("story")["attempts"]) == 7
        for columns in (40,80,120):
            page = render(columns,"b\n").split(clear)[-1]
            assert page.isascii(), page
            assert len(page.splitlines()) <= 24 and all(m.cells(row)<columns for row in page.splitlines()),page
            assert "Video decode error x 7" in page and page.count("Video decode error") == 1
            assert sorted(re.findall(r"\[(.)\]",page)) == sorted("0123456789ACFGHLYB")
        plain = render(80,"l\nd\n\nb\n","dumb")
        assert "\033" not in plain and "Software" in plain and '"attempts"' in plain
        with patch.dict(os.environ, LINES="24", NO_COLOR="1"):
            history = render(40,"9\nn\np\n\nf\n3\n\nb\n")
            assert "[13] "+m.RECIPES[12] in history and "Components  2/" in history
            assert "FPS cap" in history and "Action failed" not in history
            assert "Compatibility" in history.split(clear)[-1]
            assert "compat" not in m.config("story")
        with patch.object(m,"signature",return_value="changed"):
            page = render(80,"b\n")
            assert "Outdated report" in page and "Video decode error" not in page
        legacy = dict(state="试配中",signature="current",best=1,engine="PFS",
                      attempts=[dict(label="PFS 工作目录",result="画面变化",profile={"wine":"/雪/wine"})])
        m.save_report("story",legacy)
        original = m.report_path("story").read_bytes()
        page = render(80,"l\nb\n")
        assert page.isascii() and "PFS working directory" in page and "Display changed" in page
        assert m.load_report("story")["attempts"][0]["profile"] == legacy["attempts"][0]["profile"]
        try:
            m.accept("story")
            raise AssertionError("An unfinished trial must not be applied")
        except ValueError as error:
            assert "Finish auto-detection" in str(error)
        assert m.report_path("story").read_bytes() == original
        observed = m.diagnose(dict(result="画面变化",audio="未测"),[])
        assert observed["result"] == "Display changed" and observed["startup"] == "Game window detected"
print("Management UI: live details, results, 40/80/120 columns, shortcuts and stale reports OK")
