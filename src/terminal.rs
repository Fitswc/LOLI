use crate::ui::{fmt_ui, tr};
use std::{
    io::{self, IsTerminal, Read, Write},
    path::{Path, PathBuf},
    process::{Command, ExitStatus, Stdio},
    time::{Duration, Instant},
};

fn stty(args: &[&str]) -> io::Result<String> {
    let out = Command::new("stty")
        .args(args)
        .stdin(Stdio::inherit())
        .output()?;
    if !out.status.success() {
        return Err(io::Error::other(
            String::from_utf8_lossy(&out.stderr).into_owned(),
        ));
    }
    Ok(String::from_utf8_lossy(&out.stdout).trim().to_owned())
}

pub fn columns() -> usize {
    stty(&["size"])
        .ok()
        .and_then(|size| size.split_whitespace().nth(1)?.parse().ok())
        .filter(|n| *n > 0)
        .unwrap_or(80)
}

// SSH exposes cursor positions, not the client's fonts. Two Han characters
// should advance four cells. The library's Z key overrides this estimate.
pub fn detect_chinese() -> io::Result<bool> {
    use std::env;
    match env::var("LOLI_UI_LANG").as_deref() {
        Ok("en") => return Ok(false),
        Ok("zh") => return Ok(true),
        _ => {}
    }
    let locale = ["LC_ALL", "LC_CTYPE", "LANG"]
        .iter()
        .filter_map(|key| env::var(key).ok())
        .find(|s| !s.is_empty())
        .unwrap_or_default();
    if !env::var("TERM").is_ok_and(|t| !t.is_empty() && t != "dumb")
        || !locale
            .to_ascii_lowercase()
            .replace('-', "")
            .contains("utf8")
    {
        return Ok(false);
    }
    let Ok(saved) = stty(&["-g"]) else {
        return Ok(false);
    };
    let result =
        stty(&["-echo", "-icanon", "-isig", "min", "0", "time", "4"]).and_then(|_| query_width());
    stty(&[&saved])?;
    Ok(result.unwrap_or(false))
}

fn query_width() -> io::Result<bool> {
    use std::io::BufRead;
    let mut input = io::stdin().lock();
    // Hide the sample and erase it even on terminals that ignore conceal.
    let mut stdout = io::stdout().lock();
    stdout.write_all("\r\x1b[8m中文\x1b[0m\x1b[6n\r\x1b[2K".as_bytes())?;
    stdout.flush()?;
    let deadline = Instant::now() + Duration::from_millis(400);
    let mut reply = Vec::new();
    while reply.len() < 24 && Instant::now() < deadline {
        let Some(&byte) = input.fill_buf()?.first() else {
            return Ok(false);
        };
        // Leave any typed menu input in stdin for the first prompt.
        let valid = match reply.len() {
            0 => byte == 27,
            1 => byte == b'[',
            _ => byte.is_ascii_digit() || matches!(byte, b';' | b'R'),
        };
        if !valid {
            return Ok(false);
        }
        input.consume(1);
        if byte == b'R' {
            return Ok(std::str::from_utf8(&reply[2..])
                .ok()
                .and_then(|s| s.strip_suffix(";5"))
                .and_then(|row| row.parse::<u16>().ok())
                .is_some_and(|n| n > 0));
        }
        reply.push(byte);
    }
    Ok(false)
}

pub struct Viewer {
    farsee: PathBuf,
    graphics: Graphics,
}

#[derive(Debug, PartialEq)]
enum Graphics {
    Kitty,
    Sixel { cell: (u16, u16), pixel_mouse: bool },
}

pub fn probe() -> io::Result<Viewer> {
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return Err(io::Error::other(tr(
            "Use an interactive terminal. For SSH, use ssh -t",
            "请使用交互终端，SSH 连接请加 -t",
        )));
    }
    let farsee = crate::doctor::find("farsee").ok_or_else(|| {
        io::Error::other(tr(
            "farsee missing from PATH. Run bash scripts/build-farsee.sh and add target to PATH",
            "PATH 中找不到 farsee，请先运行 bash scripts/build-farsee.sh 并将 target 加入 PATH",
        ))
    })?;
    let saved = stty(&["-g"])?;
    stty(&["-echo", "-icanon", "-isig", "min", "0", "time", "2"])?;
    let result = query_graphics();
    stty(&[&saved])?;
    result.map(|graphics| Viewer { farsee, graphics })
}

fn query_graphics() -> io::Result<Graphics> {
    // Windows OpenSSH can send placeholder pixel sizes. Ask for the actual cell size.
    // Query mouse mode without changing it. DA1 goes last so ignored queries cost no extra round trip.
    let mut stdout = io::stdout().lock();
    stdout.write_all(b"\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\\x1b[?1016$p\x1b[16t\x1b[c")?;
    stdout.flush()?;
    let deadline = Instant::now() + Duration::from_secs(2);
    let mut reply = [0; 1024];
    let mut used = 0;
    let mut stdin = io::stdin().lock();
    while used < reply.len() && Instant::now() < deadline {
        used += stdin.read(&mut reply[used..])?;
        let bytes = &reply[..used];
        if bytes.contains(&3) {
            return Err(io::Error::other(tr(
                "Terminal detection cancelled",
                "已取消终端检测",
            )));
        }
        if bytes.ends_with(b"c") && bytes.windows(3).any(|w| w == b"\x1b[?") {
            break;
        }
    }
    parse_graphics(&String::from_utf8_lossy(&reply[..used])).ok_or_else(|| {
        io::Error::other(tr("Kitty Graphics or Sixel not detected. Connect directly via SSH with a supported terminal", "未检测到 Kitty Graphics 或 Sixel，请用支持图形的终端通过 SSH 直连"))
    })
}

fn parse_graphics(reply: &str) -> Option<Graphics> {
    if reply.contains("\x1b_Gi=31;OK\x1b\\") {
        return Some(Graphics::Kitty);
    }
    // DA1 lists Sixel as attribute 4 after the terminal type.
    let mut cell = (8, 16);
    let mut sixel = false;
    let mut pixel_mouse = false;
    for csi in reply.split("\x1b[").skip(1) {
        if let Some(status) = csi.strip_prefix("?1016;") {
            // DECRPM: set, reset (can be enabled), or permanently set.
            pixel_mouse = matches!(status, "1$y" | "2$y" | "3$y");
        }
        if let Some(attrs) = csi.strip_prefix('?').and_then(|s| s.strip_suffix('c')) {
            sixel |= attrs.split(';').skip(1).any(|v| v == "4");
        }
        if let Some((h, w)) = csi
            .strip_prefix("6;")
            .and_then(|s| s.strip_suffix('t'))
            .and_then(|s| s.split_once(';'))
            && let (Ok(w @ 1..=256), Ok(h @ 1..=256)) = (w.parse(), h.parse())
        {
            cell = (w, h);
        }
    }
    sixel.then_some(Graphics::Sixel { cell, pixel_mouse })
}

pub fn view(viewer: &Viewer, path: &Path) -> io::Result<ExitStatus> {
    let mut command = Command::new(&viewer.farsee);
    command.env_remove("LOLI_SIXEL_PIXEL_MOUSE");
    let presenter = match viewer.graphics {
        Graphics::Kitty => "kitty-direct",
        Graphics::Sixel {
            cell: (w, h),
            pixel_mouse,
        } => {
            command.env("LOLI_SIXEL_CELL", format!("{w}x{h}"));
            if pixel_mouse {
                command.env("LOLI_SIXEL_PIXEL_MOUSE", "1");
            }
            "sixel"
        }
    };
    command
        .args([
            "--presenter",
            presenter,
            "--view-scale",
            "100",
            "--clipboard",
            "off",
            "--allow-none-auth",
        ])
        .arg(format!("unix://{}", path.display()))
        .status()
        .map_err(|err| {
            io::Error::other(fmt_ui!(
                "Cannot start farsee: {err}",
                "无法启动 farsee，{err}"
            ))
        })
}

#[test]
fn graphics_requires_an_explicit_capability() {
    let wt = "\x1b[6;20;10t\x1b[?61;4;6;7;14;21;22;23;24;28;32;42;52c";
    assert_eq!(
        parse_graphics(wt),
        Some(Graphics::Sixel {
            cell: (10, 20),
            pixel_mouse: false
        })
    );
    assert_eq!(parse_graphics("\x1b[?64;14;24c"), None);
    assert_eq!(parse_graphics("\x1b[?61;4"), None);
    assert_eq!(
        parse_graphics("\x1b[6;0;999t\x1b[?61;4c"),
        Some(Graphics::Sixel {
            cell: (8, 16),
            pixel_mouse: false
        })
    );
    assert_eq!(
        parse_graphics(&format!("\x1b_Gi=31;OK\x1b\\\x1b[?1016;2$y{wt}")),
        Some(Graphics::Kitty)
    );
}

#[test]
fn sixel_requires_an_explicit_pixel_mouse_reply() {
    for (report, pixel_mouse) in [
        ("?1016;1$y", true),
        ("?1016;2$y", true),
        ("?1016;3$y", true),
        ("?1016;0$y", false),
        ("?1016;4$y", false),
        ("?1016;9$y", false),
        ("?1016;2$", false),
        ("?1006;2$y", false),
    ] {
        let reply = format!("\x1b[{report}\x1b[6;21;11t\x1b[?61;4c");
        assert_eq!(
            parse_graphics(&reply),
            Some(Graphics::Sixel {
                cell: (11, 21),
                pixel_mouse
            }),
            "{report}"
        );
    }
}
