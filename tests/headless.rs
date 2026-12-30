#![cfg(target_os = "linux")]

use std::{
    io::{self, BufRead, BufReader, Read, Write},
    os::unix::net::UnixStream,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

fn read<const N: usize>(socket: &mut UnixStream) -> io::Result<[u8; N]> {
    let mut buf = [0; N];
    socket.read_exact(&mut buf)?;
    Ok(buf)
}

// Only the RFB 3.8 None + Raw messages needed for this private WayVNC socket.
fn exercise(output: impl Read) -> io::Result<PathBuf> {
    let mut lines = BufReader::new(output).lines();
    let socket = lines
        .by_ref()
        .find_map(|line| {
            line.unwrap()
                .strip_prefix("LOLI_VNC_SOCKET=")
                .map(PathBuf::from)
        })
        .expect("loli exited before reporting its socket");
    for _ in 0..2 {
        check_input(&socket, &mut lines)?;
    }
    Ok(socket)
}

fn check_input(
    socket: &Path,
    lines: &mut impl Iterator<Item = io::Result<String>>,
) -> io::Result<()> {
    let mut vnc = UnixStream::connect(socket)?;
    vnc.set_read_timeout(Some(Duration::from_secs(4)))?;
    assert_eq!(&read::<12>(&mut vnc)?, b"RFB 003.008\n");
    vnc.write_all(b"RFB 003.008\n")?;
    let mut security = vec![0; read::<1>(&mut vnc)?[0] as usize];
    vnc.read_exact(&mut security)?;
    assert!(security.contains(&1));
    vnc.write_all(&[1])?;
    assert_eq!(read::<4>(&mut vnc)?, [0; 4]);
    vnc.write_all(&[1])?;
    let header = read::<24>(&mut vnc)?;
    let size = [5, 0, 2, 208]; // 1280 × 720 in network byte order
    assert_eq!(header[..4], size);
    assert_eq!(header[4], 32);
    let len = u32::from_be_bytes(header[20..].try_into().unwrap());
    assert!(len < 4096);
    vnc.read_exact(&mut vec![0; len as usize])?;
    vnc.write_all(&[2, 0, 0, 1, 0, 0, 0, 0])?;

    // Wait for xev's white window, not just the compositor background or cursor.
    let mut frame = vec![0; 1280 * 720 * 4];
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        vnc.write_all(&[3, 0, 0, 0, 0, 0])?;
        vnc.write_all(&size)?;
        let update = read::<16>(&mut vnc)?;
        assert_eq!(update[..8], [0, 0, 0, 1, 0, 0, 0, 0]);
        assert_eq!(update[8..12], size);
        assert_eq!(update[12..], [0; 4]);
        vnc.read_exact(&mut frame)?;
        let white = frame
            .as_chunks::<4>()
            .0
            .iter()
            .filter(|p| p[..3] == [255; 3])
            .count();
        if (4096..1280 * 720).contains(&white) {
            break;
        }
        assert!(Instant::now() < deadline, "no xev window in captured frame");
        thread::sleep(Duration::from_millis(100));
    }

    vnc.write_all(&[5, 0, 1, 64, 0, 180])?; // motion to (320, 180)
    for down in [1, 0] {
        vnc.write_all(&[5, down, 2, 128, 1, 104])?; // left button at (640, 360)
    }
    for down in [1, 0] {
        vnc.write_all(&[4, down, 0, 0, 0, 0, 0, b'a'])?;
    }
    for event in [
        "MotionNotify",
        "ButtonPress",
        "ButtonRelease",
        "KeyPress",
        "KeyRelease",
    ] {
        assert!(
            lines.any(|line| line.unwrap().starts_with(event)),
            "missing {event}"
        );
    }
    Ok(())
}

#[test]
#[ignore = "requires Sway, Xwayland, WayVNC and xev"]
fn captures_and_controls_x11_then_cleans_up() {
    let mut child = Command::new(env!("CARGO_BIN_EXE_loli"))
        .args([
            "headless", "--", "xev", "-event", "keyboard", "-event", "mouse",
        ])
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let output = child.stdout.take().unwrap();
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || tx.send(exercise(output)));
    let result = rx.recv_timeout(Duration::from_secs(20));

    // Stop the session even when the probe timed out or panicked.
    if child.try_wait().unwrap().is_none() {
        Command::new("kill")
            .arg("-TERM")
            .arg(child.id().to_string())
            .status()
            .unwrap();
    }
    let socket = result.expect("headless probe failed or timed out").unwrap();
    let runtime = socket.parent().unwrap();
    // The systemd unit finishes cleaning up after its foreground owner exits.
    let deadline = Instant::now() + Duration::from_secs(5);
    while child.try_wait().unwrap().is_none() || runtime.try_exists().unwrap() {
        if Instant::now() > deadline {
            let _ = child.kill();
            child.wait().unwrap();
            panic!("session survived SIGTERM: {}", runtime.display());
        }
        thread::sleep(Duration::from_millis(50));
    }
}

#[test]
#[ignore = "requires Sway, Xwayland, WayVNC and xdpyinfo"]
fn custom_size_and_app_exit_status() {
    let output = Command::new(env!("CARGO_BIN_EXE_loli"))
        .args([
            "headless",
            "--size",
            "960x540",
            "--",
            "sh",
            "-c",
            r#"xdpyinfo && printf '%s\n' "$1" && exit 7"#,
            "app",
            "literal $HOME",
        ])
        .output()
        .unwrap();
    assert_eq!(
        output.status.code(),
        Some(7),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8(output.stdout).unwrap();
    assert!(stdout.contains("960x540 pixels"));
    assert!(stdout.contains("literal $HOME"));
    let socket = stdout
        .lines()
        .find_map(|s| s.strip_prefix("LOLI_VNC_SOCKET="))
        .unwrap();
    assert!(
        !PathBuf::from(socket)
            .parent()
            .unwrap()
            .try_exists()
            .unwrap()
    );
}
