use crate::ui::{fmt_ui, tr};
use std::{
    env,
    ffi::{OsStr, OsString},
    fs,
    io::{self, BufRead, BufReader, IsTerminal, Read, Write},
    os::unix::{
        net::{UnixDatagram, UnixStream},
        process::ExitStatusExt,
    },
    path::{Path, PathBuf},
    process::{self, Child, Command, ExitCode, ExitStatus, Stdio},
    thread,
    time::{Duration, Instant},
};

pub const SIZES: [&str; 3] = ["960x540", "1280x720", "1920x1080"];

pub fn status_command() -> Command {
    let mut command = Command::new("systemctl");
    command.args([
        "--user",
        "show",
        "loli-game.service",
        "-p",
        "ActiveState",
        "-p",
        "StatusText",
    ]);
    command
}

pub fn run(mode: &str, args: Vec<OsString>) -> ExitCode {
    if matches!(mode, "status" | "attach" | "audio") {
        if !args.is_empty() {
            eprintln!("{}", crate::HELP);
            return ExitCode::from(2);
        }
        return finish(if mode == "audio" {
            game_dir().and_then(|dir| crate::audio::stream(dir, false))
        } else if mode == "status" {
            status_command().status()
        } else {
            attach(None)
        });
    }
    let interactive = mode != "headless";
    let (id, params) = match (mode, args.as_slice()) {
        ("play", [id, params @ ..]) if crate::play::valid_id(id) => (Some(id), params),
        ("play", _) => {
            eprintln!("{}", crate::HELP);
            return ExitCode::from(2);
        }
        _ => (None, args.as_slice()),
    };
    let (audio, params) = match params {
        [flag, rest @ ..] if id.is_some() && flag == "--audio" => (true, rest),
        [rest @ .., flag] if id.is_some() && (flag == "-audio_on" || flag == "-audio_off") => {
            (flag == "-audio_on", rest)
        }
        _ => (false, params),
    };
    if id.is_some()
        && params
            .iter()
            .any(|arg| arg == "-audio_on" || arg == "-audio_off")
    {
        eprintln!(
            "{}",
            tr(
                "Specify audio mode only once, at the end.",
                "声音开关只能在命令末尾指定一次。"
            )
        );
        return ExitCode::from(2);
    }
    let (size, app) = match params {
        [sep, app @ ..] if sep == "--" => (SIZES[1], app),
        [flag, size, sep, app @ ..] if flag == "--size" && sep == "--" => {
            (size.to_str().unwrap_or_default(), app)
        }
        _ => ("", &[][..]),
    };
    if !SIZES.contains(&size) || app.is_empty() {
        eprintln!("{}", crate::HELP);
        return ExitCode::from(2);
    }

    let result = match id
        .map(|id| crate::play::Game::prepare(id, &app[0]))
        .transpose()
    {
        Err(e) => Err(e),
        Ok(game) if env::var_os("LOLI_HEADLESS_WORKER").is_some() => {
            session(size, app, interactive, game, audio)
        }
        Ok(_) if audio => crate::audio::check().and_then(|()| launch(mode, &args, interactive)),
        Ok(_) => launch(mode, &args, interactive),
    };
    finish(result)
}

fn finish(result: io::Result<ExitStatus>) -> ExitCode {
    match result {
        Ok(status) => ExitCode::from(status.code().unwrap_or(1) as u8),
        Err(error) => {
            eprintln!("loli  {error}");
            ExitCode::FAILURE
        }
    }
}

pub(crate) fn spawn(cmd: &mut Command) -> io::Result<Child> {
    cmd.spawn().map_err(|err| {
        io::Error::new(
            err.kind(),
            fmt_ui!(
                "Cannot start {:?}: {err}",
                "无法启动 {:?}，{err}",
                cmd.get_program()
            ),
        )
    })
}

pub(crate) fn game_dir() -> io::Result<PathBuf> {
    env::var_os("XDG_RUNTIME_DIR")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .map(|p| p.join("loli-game"))
        .ok_or_else(|| {
            io::Error::other(tr(
                "Missing XDG_RUNTIME_DIR. Check the systemd user session",
                "缺少 XDG_RUNTIME_DIR，请检查 systemd 用户会话",
            ))
        })
}

fn attach(viewer: Option<crate::terminal::Viewer>) -> io::Result<ExitStatus> {
    let dir = game_dir()?;
    // Keep the exit code readable even after systemd removes the runtime directory.
    let mut exit = fs::File::open(dir.join("exit")).map_err(|e| {
        if e.kind() == io::ErrorKind::NotFound {
            io::Error::other(tr(
                "No game to attach to. Check loli status",
                "没有可连接的游戏，请用 loli status 检查状态",
            ))
        } else {
            e
        }
    })?;
    exit.try_lock().map_err(|e| match e {
        fs::TryLockError::WouldBlock => {
            io::Error::other(tr("Another terminal is attached", "已有终端连接游戏"))
        }
        fs::TryLockError::Error(e) => e,
    })?;
    let viewer = match viewer {
        Some(v) => v,
        None => crate::terminal::probe()?,
    };
    let result = crate::terminal::view(&viewer, &dir.join("vnc.sock"));
    let mut code = [0];
    if exit.read(&mut code)? == 1 {
        return Ok(ExitStatus::from_raw(i32::from(code[0]) << 8));
    }
    result
}

fn launch(mode: &str, args: &[OsString], interactive: bool) -> io::Result<ExitStatus> {
    let viewer = interactive.then(crate::terminal::probe).transpose()?;
    // WSLg owns a read-only X11 directory. Only this unit gets a writable mount.
    let mut cmd = Command::new("systemd-run");
    if mode == "play" {
        cmd.args([
            "--unit=loli-game.service",
            "--property=Type=notify",
            "--property=RuntimeDirectory=loli-game",
        ]);
    } else {
        cmd.args([
            "--pipe",
            "--wait",
            &format!("--property=RuntimeDirectory=loli-{}", process::id()),
        ]);
    }
    cmd.args([
        "--user",
        "--quiet",
        "--collect",
        "--same-dir",
        "--expand-environment=no",
        "--setenv=PATH",
        "--setenv=LOLI_HEADLESS_WORKER=1",
        "--property=TemporaryFileSystem=/tmp/.X11-unix:mode=0700",
        "--property=PrivateNetwork=yes",
        "--property=RuntimeDirectoryMode=0700",
        "--property=TimeoutStopSec=2s",
    ])
    .args(
        ["XDG_DATA_HOME", "LC_ALL", "LANG"]
            .into_iter()
            .filter(|name| mode == "play" && env::var_os(name).is_some())
            .map(|name| format!("--setenv={name}")),
    )
    .arg("--")
    .arg(env::current_exe()?)
    .arg(mode)
    .args(args);
    if mode == "play" {
        game_dir()?;
        let status = cmd.status()?;
        if !status.success() {
            return Err(io::Error::other(tr(
                "Game failed to start. Use loli attach for an existing session. See journalctl --user -u loli-game",
                "游戏启动失败，已有会话请用 loli attach，日志见 journalctl --user -u loli-game",
            )));
        }
        return attach(viewer);
    }
    // The headless worker stops on one byte or EOF. A PTY can send Enter to return.
    let manual = !interactive && io::stdin().is_terminal();
    if manual {
        println!(
            "{}",
            tr(
                "Press Enter to stop the headless program.",
                "无头程序运行期间按回车结束本次运行。"
            )
        );
    }
    let mut unit = spawn(
        cmd.stdout(if interactive {
            Stdio::piped()
        } else {
            Stdio::inherit()
        })
        .stdin(if manual {
            Stdio::inherit()
        } else {
            Stdio::piped()
        }),
    )?;
    // wait() would close stdin. EOF tells the unit its foreground owner is gone.
    let keep_alive = unit.stdin.take();
    let (Some(viewer), Some(output)) = (viewer, unit.stdout.take()) else {
        return unit.wait();
    };
    let mut output = BufReader::new(output);
    let mut line = String::new();
    let result = output.read_line(&mut line).and_then(|_| {
        let path = line
            .trim_end()
            .strip_prefix("LOLI_VNC_SOCKET=")
            .filter(|s| s.starts_with('/'))
            .ok_or_else(|| {
                io::Error::other(tr(
                    "Missing private WayVNC socket path",
                    "未收到私有 WayVNC 套接字路径",
                ))
            })?;
        crate::terminal::view(&viewer, path.as_ref())
    });
    drop(keep_alive);
    let status = unit.wait()?;
    // A normal app exit also closes VNC, which farsee reports as a connection error.
    if !status.success() || output.fill_buf()?.starts_with(b"APP_EXIT") {
        return Ok(status);
    }
    result
}

pub(crate) fn running(child: &mut Child, name: &str) -> io::Result<()> {
    if let Some(status) = child.try_wait()? {
        return Err(io::Error::other(fmt_ui!(
            "{name} exited early ({status})",
            "{name} 提前退出 ({status})"
        )));
    }
    Ok(())
}

pub(crate) fn wait_for(
    child: &mut Child,
    name: &str,
    mut ready: impl FnMut() -> io::Result<bool>,
) -> io::Result<()> {
    let deadline = Instant::now() + Duration::from_secs(10);
    while !ready()? {
        running(child, name)?;
        if Instant::now() >= deadline {
            return Err(io::Error::other(fmt_ui!(
                "{name} timed out during startup",
                "{name} 启动超时"
            )));
        }
        thread::sleep(Duration::from_millis(50));
    }
    running(child, name)
}

// bind() creates the path before listen() can accept a client.
pub(crate) fn socket_ready(socket: &Path) -> io::Result<bool> {
    match UnixStream::connect(socket) {
        Ok(_) => Ok(true),
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
            ) =>
        {
            Ok(false)
        }
        Err(e) => Err(e),
    }
}

fn session(
    size: &str,
    app: &[OsString],
    interactive: bool,
    game: Option<crate::play::Game<'_>>,
    audio: bool,
) -> io::Result<ExitStatus> {
    if game.is_none() {
        thread::spawn(|| {
            let _ = io::stdin().read_exact(&mut [0]);
            process::exit(0);
        });
    }
    let dir = PathBuf::from(env::var_os("RUNTIME_DIRECTORY").ok_or_else(|| {
        io::Error::other(tr(
            "Missing systemd runtime directory",
            "缺少 systemd 运行目录",
        ))
    })?);
    let config = dir.join("sway.conf");
    let ready = dir.join("display");
    let socket = dir.join("vnc.sock");
    let mut file = fs::File::create_new(&config)?;
    writeln!(
        file,
        "output * mode {size}\nxwayland force\ndefault_border none\nswaybg_command -"
    )?;
    writeln!(
        file,
        r#"exec printf '%s\n' "$WAYLAND_DISPLAY" "$DISPLAY" "$SWAYSOCK" > "$XDG_RUNTIME_DIR/env.tmp" && mv "$XDG_RUNTIME_DIR/env.tmp" "$XDG_RUNTIME_DIR/display""#
    )?;

    let mut compositor = Command::new("sway");
    if !game.as_ref().is_some_and(crate::play::Game::uses_vulkan) {
        compositor
            .env("WLR_RENDERER", "pixman")
            .env("XWAYLAND_NO_GLAMOR", "1");
    }
    let mut sway = spawn(
        compositor
            .arg("-c")
            .arg(config)
            .env("XDG_RUNTIME_DIR", &dir)
            .env("WLR_BACKENDS", "headless")
            .env("WLR_LIBINPUT_NO_DEVICES", "1")
            .env_remove("DISPLAY")
            .env_remove("WAYLAND_DISPLAY")
            .env_remove("SWAYSOCK")
            .stderr(if interactive {
                Stdio::null()
            } else {
                Stdio::inherit()
            })
            .stdout(Stdio::null())
            .stdin(Stdio::null()),
    )?;
    wait_for(&mut sway, "Sway", || ready.try_exists())?;
    let display = fs::read_to_string(ready)?;
    let lines: Vec<_> = display.lines().collect();
    let [wayland, x11, ipc] = lines.as_slice() else {
        return Err(io::Error::other(tr(
            "Incomplete display environment",
            "显示环境不完整",
        )));
    };
    if lines.iter().any(|value| value.is_empty()) {
        return Err(io::Error::other(tr(
            "Check Sway and Xwayland",
            "请检查 Sway 和 Xwayland",
        )));
    }
    let command = |name: &OsStr| {
        let mut cmd = Command::new(name);
        cmd.env("XDG_RUNTIME_DIR", &dir)
            .env("WAYLAND_DISPLAY", wayland)
            .env("DISPLAY", x11)
            .env("SWAYSOCK", ipc)
            .env_remove("LOLI_HEADLESS_WORKER")
            .stdin(Stdio::null());
        if interactive {
            cmd.stdout(Stdio::null()).stderr(Stdio::null());
        }
        cmd
    };
    let mut vnc = spawn(
        command(OsStr::new("wayvnc"))
            .arg("--max-fps")
            .arg(game.as_ref().map_or(30, crate::play::Game::fps).to_string())
            .args(["-C", "/dev/null", "-R", "-S"])
            .arg(dir.join("ctl"))
            .arg("-u")
            .arg(&socket),
    )?;
    wait_for(&mut vnc, "WayVNC", || {
        running(&mut sway, "Sway")?;
        socket_ready(&socket)
    })?;
    let mut program = if let Some(game) = &game {
        game.command(command(game.wine.as_os_str()))?
    } else {
        command(&app[0])
    };
    if audio {
        crate::audio::start(&dir, &mut program)?;
    }
    let trial = game.is_some() && env::var_os("LOLI_TRIAL").is_some();
    let errors = if let Some(game) = &game {
        let folder = crate::play::data_home()?.join("errors");
        fs::create_dir_all(&folder)?;
        program.stderr(Stdio::piped());
        let temp = folder.join(format!(".{}.{}", game.id, process::id()));
        let file = fs::File::create_new(&temp)?;
        fs::rename(temp, folder.join(game.id))?;
        Some(file)
    } else {
        None
    };
    let mut child = spawn(program.args(&app[1..]))?;
    if let Some(mut log) = errors {
        let mut reader = BufReader::new(child.stderr.take().unwrap());
        thread::spawn(move || {
            let mut line = Vec::new();
            let mut count = 0;
            loop {
                line.clear();
                match reader.by_ref().take(8192).read_until(b'\n', &mut line) {
                    Ok(0) | Err(_) => break,
                    _ => {}
                }
                if !interactive {
                    let _ = io::stderr().write_all(&line);
                }
                if count < 128
                    && let Some(dll) = missing_library(&line)
                {
                    let _ = writeln!(log, "{dll}");
                    count += 1;
                }
                if trial && count < 128 && media_error(&line) {
                    let detail: String = String::from_utf8_lossy(&line)
                        .chars()
                        .filter(|c| !c.is_control())
                        .take(480)
                        .collect();
                    let _ = writeln!(log, "!video {detail}");
                    count += 1;
                }
            }
        });
    }
    if trial {
        let mut observer = spawn(
            command(OsStr::new("python3"))
                .args(["-I", "-B", "-c", include_str!("../scripts/observe.py")])
                .arg(crate::play::data_home()?.join("observation.json"))
                .arg(if audio { "on" } else { "off" }),
        )?;
        loop {
            if let Some(status) = child.try_wait()? {
                return Err(io::Error::other(fmt_ui!(
                    "Test process exited early: {status}",
                    "测试进程提前退出 {status}"
                )));
            }
            if let Some(status) = observer.try_wait()? {
                return Ok(status);
            }
            running(&mut sway, "Sway")?;
            thread::sleep(Duration::from_millis(100));
        }
    }
    let mut exit = if let Some(game) = &game {
        let file = fs::File::create_new(dir.join("exit"))?;
        let notify = env::var_os("NOTIFY_SOCKET")
            .ok_or_else(|| io::Error::other(tr("Missing NOTIFY_SOCKET", "缺少 NOTIFY_SOCKET")))?;
        UnixDatagram::unbound()?
            .send_to(format!("READY=1\nSTATUS={}", game.id).as_bytes(), notify)?;
        Some(file)
    } else {
        println!("LOLI_VNC_SOCKET={}", socket.display());
        None
    };
    loop {
        if let Some(status) = child.try_wait()? {
            if let Some(file) = &mut exit {
                file.write_all(&[status.code().unwrap_or(1) as u8])?;
            } else if interactive {
                println!("APP_EXIT");
            }
            return Ok(status);
        }
        running(&mut sway, "Sway")?;
        running(&mut vnc, "WayVNC")?;
        thread::sleep(Duration::from_millis(100));
    }
}

fn media_error(line: &[u8]) -> bool {
    let text = String::from_utf8_lossy(line).to_ascii_lowercase();
    [
        "winegstreamer",
        "quartz",
        "mfplat",
        "mfreadwrite",
        "gstreamer",
        "mciqtz",
        "decoder",
        "decodebin",
        "video/x-",
        "audio/x-",
    ]
    .iter()
    .any(|s| text.contains(s))
        && [
            "err:",
            "failed to",
            "missing plugin",
            "missing decoder",
            "missing a plug-in",
            "no decoder",
            "not-negotiated",
        ]
        .iter()
        .any(|s| text.contains(s))
}

fn missing_library(line: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(line).to_ascii_lowercase();
    let name = text
        .split_once("err:module:import_dll library ")?
        .1
        .split_whitespace()
        .next()?;
    (text.contains("not found")
        && name.ends_with(".dll")
        && name.len() <= 128
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b)))
    .then(|| name.to_owned())
}

#[test]
fn diagnostic_keeps_only_missing_dll_names() {
    assert!(media_error(b"err:winegstreamer: failed to create decoder"));
    assert!(media_error(
        b"Missing decoder: Advanced Streaming Format (ASF) (video/x-ms-asf)"
    ));
    assert!(!media_error(b"fixme:quartz stub"));
    assert_eq!(
        missing_library(
            br"00:err:module:import_dll Library MSVCP140.dll (which is needed by C:\abc) not found"
        )
        .as_deref(),
        Some("msvcp140.dll")
    );
    assert!(missing_library(b"err:module:import_dll Library ../x.dll not found").is_none());
}
