use crate::headless::{running, socket_ready, spawn, wait_for};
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
            return Err(io::Error::other(format!(
                "Audio requires {tool}. Run loli doctor --audio"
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
        return Err(io::Error::other("Cannot create game audio output"));
    }
    game.env("PULSE_SERVER", server(dir))
        .env("PULSE_SINK", "loli")
        .env("PIPEWIRE_RUNTIME_DIR", dir)
        .env_remove("PIPEWIRE_REMOTE");
    Ok(())
}

fn check_source(dir: &Path) -> io::Result<()> {
    if !dir.join("exit").try_exists()? || !dir.join("pulse/native").try_exists()? {
        return Err(io::Error::other(
            "No audio stream. Enable audio in game setting 3 before launch or use -audio_on",
        ));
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
                io::Error::other("No player waiting. Open a separate SSH audio channel first.")
            } else {
                e
            }
        })?;
    Ok(())
}

pub fn stream(dir: PathBuf, from_menu: bool) -> io::Result<ExitStatus> {
    if io::stdout().is_terminal() {
        return Err(io::Error::other("Use ssh -T to stream audio to a player"));
    }
    check_source(&dir)?;
    let lock = fs::File::open(dir.join("pulse"))?;
    lock.try_lock().map_err(|e| match e {
        fs::TryLockError::WouldBlock => io::Error::other("Audio already connected"),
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
        eprintln!("Select M in the library within 60 seconds to connect the player.");
        let mut request = [0; 5];
        let mut received = Err(io::Error::other("Timed out waiting for the menu"));
        for _ in 0..60 {
            if !pulse.join("native").exists() {
                received = Err(io::Error::other("Game audio ended"));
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
            return Err(io::Error::other("Invalid playback request"));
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
