use crate::headless::{running, socket_ready, spawn, wait_for};
use crate::ui::{fmt_ui, tr};
use std::{
    fs,
    io::{self, IsTerminal},
    os::{
        fd::AsRawFd,
        unix::{fs::FileTypeExt, net::UnixDatagram, process::CommandExt},
    },
    path::{Path, PathBuf},
    process::{Command, ExitStatus, Stdio},
    time::Duration,
};

pub const TOOLS: [&str; 5] = [
    "pipewire",
    "pipewire-pulse",
    "wireplumber",
    "pactl",
    "ffmpeg",
];

pub fn check() -> io::Result<()> {
    for tool in TOOLS {
        if crate::doctor::find(tool).is_none() {
            return Err(io::Error::other(fmt_ui!(
                "Audio requires {tool}. Run loli doctor --audio",
                "有声模式缺少 {tool}，请运行 loli doctor --audio"
            )));
        }
    }
    Ok(())
}

fn server(dir: &Path) -> String {
    format!("unix:{}/pulse/native", dir.display())
}

pub fn start(dir: &Path, game: &mut Command) -> io::Result<()> {
    // A separate graph keeps desktop streams and physical inputs out of the mix.
    let command = |name: &str| {
        let mut cmd = Command::new(name);
        cmd.env("HOME", dir)
            .env("XDG_RUNTIME_DIR", dir)
            .env("XDG_STATE_HOME", dir)
            .env("XDG_CONFIG_HOME", dir)
            .env("PIPEWIRE_RUNTIME_DIR", dir)
            .env_remove("PIPEWIRE_REMOTE")
            .env_remove("DBUS_SESSION_BUS_ADDRESS")
            .env("PULSE_RUNTIME_PATH", dir.join("pulse"))
            .env("PULSE_SERVER", server(dir))
            .stdin(Stdio::null())
            .stdout(Stdio::null());
        cmd
    };
    let mut pw = spawn(&mut command("pipewire"))?;
    wait_for(&mut pw, "PipeWire", || {
        socket_ready(&dir.join("pipewire-0"))
    })?;
    // systemd owns these processes for the lifetime of the game, not the SSH channel.
    let mut policy = spawn(command("wireplumber").args(["-p", "policy"]))?;
    let mut pulse = spawn(&mut command("pipewire-pulse"))?;
    wait_for(&mut pulse, "PipeWire Pulse", || {
        running(&mut policy, "WirePlumber")?;
        socket_ready(&dir.join("pulse/native"))
    })?;
    let status = command("pactl")
        .args([
            "load-module",
            "module-null-sink",
            "sink_name=loli",
            "rate=48000",
            "channels=2",
        ])
        .status()?;
    running(&mut policy, "WirePlumber")?;
    if !status.success() {
        return Err(io::Error::other(tr(
            "Cannot create game audio output",
            "无法创建游戏音频输出",
        )));
    }
    game.env("PULSE_SERVER", server(dir))
        .env("PULSE_SINK", "loli")
        .env("PIPEWIRE_RUNTIME_DIR", dir)
        .env_remove("PIPEWIRE_REMOTE");
    Ok(())
}

fn check_source(dir: &Path) -> io::Result<()> {
    if !dir.join("exit").try_exists()? || !dir.join("pulse/native").try_exists()? {
        return Err(io::Error::other(tr(
            "No audio stream. Enable audio in game setting 3 before launch or use -audio_on",
            "没有可连接的音频，请在游戏设置 3 开启声音后启动，或使用 -audio_on",
        )));
    }
    Ok(())
}

pub fn connect_player() -> io::Result<()> {
    let dir = crate::headless::game_dir()?;
    check_source(&dir)?;
    let socket = UnixDatagram::unbound()?;
    socket.set_nonblocking(true)?;
    socket
        .send_to(b"play", dir.join("pulse/player.sock"))
        .map_err(|e| {
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
            ) {
                io::Error::other(tr(
                    "No player waiting. Open a separate SSH audio channel first.",
                    "没有等待中的播放器。请先连接独立 SSH 播放通道。",
                ))
            } else {
                e
            }
        })?;
    Ok(())
}

pub fn stream(dir: PathBuf, from_menu: bool) -> io::Result<ExitStatus> {
    if io::stdout().is_terminal() {
        return Err(io::Error::other(tr(
            "Use ssh -T to stream audio to a player",
            "请使用 ssh -T 将音频传给播放器",
        )));
    }
    check_source(&dir)?;
    let lock = fs::File::open(dir.join("pulse"))?;
    lock.try_lock().map_err(|e| match e {
        fs::TryLockError::WouldBlock => {
            io::Error::other(tr("Audio already connected", "已有音频连接"))
        }
        fs::TryLockError::Error(e) => e,
    })?;
    if from_menu {
        // Only the lock owner can replace a stale socket left by a dropped SSH channel.
        // Anchor cleanup to this session even if a new game reuses the runtime path.
        let pulse = PathBuf::from(format!("/proc/self/fd/{}", lock.as_raw_fd()));
        let path = pulse.join("player.sock");
        if fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_socket()) {
            fs::remove_file(&path)?;
        }
        let player = UnixDatagram::bind(&path)?;
        player.set_read_timeout(Some(Duration::from_secs(1)))?;
        eprintln!(
            "{}",
            tr(
                "Select M in the library within 60 seconds to connect the player.",
                "请在 60 秒内从游戏库选择 M 连接播放器。"
            )
        );
        let mut request = [0; 5];
        let mut received = Err(io::Error::other(tr(
            "Timed out waiting for the menu",
            "等待菜单连接超时",
        )));
        for _ in 0..60 {
            if !pulse.join("native").exists() {
                received = Err(io::Error::other(tr("Game audio ended", "游戏音频已结束")));
                break;
            }
            match player.recv(&mut request) {
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
                    ) =>
                {
                    continue;
                }
                result => {
                    received = result;
                    break;
                }
            }
        }
        let _ = fs::remove_file(path);
        if received? != 4 || &request[..4] != b"play" {
            return Err(io::Error::other(tr(
                "Invalid playback request",
                "无效的播放请求",
            )));
        }
        check_source(&dir)?;
    }
    // Pass the lock through exec on the unused stdin so it lasts exactly as long as FFmpeg.
    Err(Command::new("ffmpeg")
        .stdin(lock)
        .args([
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "pulse",
            "-server",
            &server(&dir),
            "-fragment_size",
            "3840",
            "-probesize",
            "32",
            "-analyzeduration",
            "1",
            "-i",
            "loli.monitor",
            "-af",
            "aresample=async=100",
            "-c:a",
            "libopus",
            "-b:a",
            "96k",
            "-f",
            "ogg",
            "-page_duration",
            "40000",
            "-flush_packets",
            "1",
            "pipe:1",
        ])
        .exec())
}
