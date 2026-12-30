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
    labels = ["当前配置","PFS 工作目录","简中与 DLL","媒体 builtin","媒体 software","媒体 native","WineD3D"]
    clear = "\033[2J\033[H"
    with patch.object(m.shutil,"which",return_value="/usr/bin/wine"), \
         patch.object(m,"signature",return_value="current"), \
         patch.object(m,"inspect_media",return_value=dict(state="文件解码通过",files=[],missing=[])), \
         patch.object(m,"candidates",return_value=[(name,{}) for name in labels]), \
         patch.object(m,"trial",return_value=dict(result="视频解码错误")), \
         patch.object(m.select_io,"select",side_effect=[([1],[],[])]+[([],[],[])]*6):
        run = render(80,"c\nyes\nl\nb\n")
        assert "没有试配记录" not in run and "等待首个结果" in run
        assert "[7/7]  正在试配  WineD3D" in run
        assert len(m.load_report("story")["attempts"]) == 7
        for columns in (40,80,120):
            page = render(columns,"b\n").split(clear)[-1]
            assert len(page.splitlines()) <= 24 and all(m.cells(row)<columns for row in page.splitlines()),page
            assert "视频解码错误 × 7" in page and page.count("视频解码错误") == 1
            assert sorted(re.findall(r"\[(.)\]",page)) == sorted("0123456789ACFGHLYB")
        plain = render(80,"l\nd\n\nb\n","dumb")
        assert "\033" not in plain and "软件解码" in plain and '"attempts"' in plain
        with patch.dict(os.environ, LINES="24", NO_COLOR="1"):
            history = render(40,"9\nn\np\n\nf\n3\n\nb\n")
            assert "[13] "+m.RECIPES[12] in history and "依赖组件  2/" in history
            assert "帧率上限 / FPS" in history and "操作未完成" not in history
            assert "兼容性管理" in history.split(clear)[-1]
            assert "compat" not in m.config("story")
        with patch.object(m,"signature",return_value="changed"):
            page = render(80,"b\n")
            assert "记录已过期" in page and "视频解码错误" not in page
print("Management UI: live details, results, 40/80/120 columns, shortcuts and stale reports OK")
