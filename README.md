# GalgameEverywhere (LOLI)

**简体中文** · [English](README_en.md)

LOLI 让你在 SSH 终端里玩 Windows 视觉小说。游戏通过 Wine 在无显示器的 Linux 服务器上运行，终端负责显示画面和传递键鼠输入。你可以断开画面，稍后从另一台设备接回同一场游戏。

## 安装服务端

- **服务器**需要可用的 systemd 用户会话，并允许用户服务创建私有挂载和网络命名空间。使用普通账户运行 LOLI。游戏会话没有外网访问权限。Wine 前缀不能隔离服务器文件，请只运行可信的游戏。
- **游玩设备**需要 SSH 和支持 Kitty Graphics 或 Sixel 的终端。声音可选，需要本地播放器。

以下以 Ubuntu 26.04 为例。先准备好近期稳定版 Rust 和 Cargo，将游戏文件放在服务器上，然后在服务器的项目根目录执行以下命令。

```bash
sudo apt update
sudo apt install build-essential curl patch python3 libssl-dev zlib1g-dev libsixel-dev \
  sway xwayland wayvnc wine wine64 fonts-wine fonts-noto-cjk

cargo build --release --locked
bash scripts/build-farsee.sh
install -Dm755 -t "$HOME/.local/bin" target/release/loli target/farsee
export PATH="$HOME/.local/bin:$PATH"
systemctl --user is-system-running
loli doctor
```

构建脚本会下载并校验指定版本的 farsee，应用 Unix 套接字和 Sixel 补丁。重新登录后，请确保 `~/.local/bin` 仍在 `PATH` 中。`doctor` 只检查可执行文件，无法判断终端图形支持或具体游戏的兼容性。

## 启动第一款游戏

1. 在本地终端运行 `ssh -t player@server`，将用户名和地址换成自己的。登录后运行 `loli menu`。在游戏库输入 `Z` 可切换中英文，也可以用 `LOLI_UI_LANG=zh loli menu` 直接打开中文菜单。
2. 输入 `A` 并回车，填写游戏 ID 和服务器上的 EXE 绝对路径。菜单中直接粘贴路径，不加引号。ID 可用字母、数字、下划线和连字符，不能以连字符开头。
3. 在游戏设置中输入 `P` 启动。默认分辨率为 `1280x720`，声音关闭。选项 `2` 可切换分辨率，`3` 可开关声音，设置在下次启动时生效。

也可以跳过菜单，在服务器上直接启动。请将示例路径替换为实际路径。

```bash
loli play story --size 1280x720 -- "$HOME/Games/Story/game.exe"
```

每款游戏使用独立的 Wine 前缀。首次启动会把 EXE 所在目录映射为 `C:\Game`，不同目录请使用不同的 ID。配置和前缀默认保存在 `~/.local/share/loli/`，设置了绝对路径的 `XDG_DATA_HOME` 时保存在其下的 `loli/`。

日常启动只需选游戏编号，再按 `P`。`X` 展开高级设置，`B` 返回。`C` 自动试配，`F` 调整视频和帧率，`E` 管理本游戏的运行环境。原设置编号和游戏库的 `V`、`C`、`F` 快捷键仍可用。

## 断开、继续与结束

每个 Linux 用户同时只能运行一个后台游戏。先按 `Ctrl+]`，松开后再按 `q`，游戏会继续运行。在游戏库按 `Q` 只退出菜单。优先在游戏内保存并退出。游戏无响应时，在游戏库按 `S`，核对游戏 ID 后输入 `y` 结束当前用户的后台游戏。直接回车取消。**结束会话不会自动保存游戏进度。**

| 操作 | 在服务器上执行 |
| --- | --- |
| 查看当前会话 | `loli status` |
| 结束当前游戏 | `loli stop`，确认后停止。脚本可用 `loli stop --yes` 跳过询问 |
| 恢复画面和输入 | `loli attach` 或在游戏库输入 `R` |
| 查看已登记的游戏和已有前缀 | `loli list` |
| 排查启动失败 | `journalctl --user -u loli-game` |

如果要在所有 SSH 连接关闭后继续运行，请用 `loginctl show-user "$USER" -p Linger` 检查账户设置。若为 `no`，最后一次注销后用户服务可能停止。可按需运行 `loginctl enable-linger "$USER"`，该设置影响此账户的所有用户服务。服务器重启后无法恢复原进程，请及时存档。

## 管理运行环境（Prefix）

在游戏库按 `T` 再按 `E` 查看环境列表，包括尚未登记 EXE 的旧环境。也可以选游戏后直接按 `E`。页面显示类型、实际路径和磁盘占用。`1` 预览删除范围，`2` 修复已登记游戏当前运行时的依赖，`D` 删除所选环境。

**删除不可撤销，环境内的存档也会丢失。** 请先备份存档，关闭相关游戏和管理任务。LOLI 保留外部游戏原件、游戏登记、其他环境和共享运行时。它会清理对应图形安装记录，并使旧推荐失效。重新启动可创建新环境，可能需要重新安装依赖。只想恢复设置时，请在高级设置中选 `0`。

```bash
loli prefix list
loli prefix delete story --dry-run
loli prefix delete story --wine
loli prefix delete story --proton --dry-run
```

只有一套环境时可以省略类型。两套并存时，菜单会让你选择，命令行须加 `--wine` 或 `--proton`。预览不会删除数据。实际删除须逐字输入游戏 ID，直接回车取消。显示的占用量包含整个目录，实际释放空间可能因硬链接而不同。

## 可选音频

在服务器上安装音频组件并检查依赖。

```bash
sudo apt install pipewire-bin pipewire-pulse wireplumber pulseaudio-utils ffmpeg
loli doctor --audio
```

启动前在游戏设置的 `3` 中开启声音，或在 `loli play` 命令末尾加上 `-audio_on`。游戏启动后，在**本地设备的第二个终端**中用同一账户连接。以下示例需要本地安装 `ffplay`，并使用支持二进制管道的 shell。

```bash
ssh -T player@server '~/.local/bin/loli audio' | ffplay -nodisp -autoexit -f ogg pipe:0
```

## 常见问题

- **没有画面**　请用支持 Kitty Graphics 或 Sixel 的终端直接连接 SSH，避开会过滤终端控制序列的中间程序。带宽有限时，可将分辨率调至 `960x540`，或在游戏库输入 `F` 降低帧率上限。
- **游戏启动失败或缺少资源**　游戏库的 `V` 管理运行时，`C` 打开兼容性设置。若游戏依赖当前工作目录，可运行 `loli cwd story game` 固定为 `C:\Game`，再启动游戏。用 `loli cwd story --reset` 恢复默认行为。
