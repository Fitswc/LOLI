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
        return Err(io::Error::other(
            "Use an interactive terminal. For SSH, use ssh -t",
        ));
    }
    let farsee = crate::doctor::find("farsee").ok_or_else(|| {
        io::Error::other(
            "farsee missing from PATH. Run bash scripts/build-farsee.sh and add target to PATH",
        )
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
            return Err(io::Error::other("Terminal detection cancelled"));
        }
        if bytes.ends_with(b"c") && bytes.windows(3).any(|w| w == b"\x1b[?") {
            break;
        }
    }
    parse_graphics(&String::from_utf8_lossy(&reply[..used])).ok_or_else(|| {
        io::Error::other("Kitty Graphics or Sixel not detected. Connect directly via SSH with a supported terminal")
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
        .map_err(|err| io::Error::other(format!("Cannot start farsee: {err}")))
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
