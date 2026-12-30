#![cfg(target_os = "linux")]

use std::{env, fs, os::unix::fs::symlink, process::Command};

const LOLI: &str = env!("CARGO_BIN_EXE_loli");

#[test]
fn version_and_usage() {
    let version = Command::new(LOLI).arg("--version").output().unwrap();
    assert!(version.status.success());
    assert_eq!(
        version.stdout,
        concat!("loli ", env!("CARGO_PKG_VERSION"), "\n").as_bytes()
    );

    for args in [
        vec!["menu", "extra"],
        vec!["list", "extra"],
        vec!["stop", "other"],
        vec!["stop", "--yes", "other"],
        vec!["prefix"],
        vec!["prefix", "list", "other"],
        vec!["prefix", "delete", "../other"],
        vec!["prefix", "delete", "story", "--wine", "--proton"],
        vec!["prefix", "delete", "story", "--dry-run", "--dry-run"],
        vec!["prefix", "delete", "story", "--force"],
        vec!["connect"],
        vec!["connect", "player@server", "attach"],
        vec!["play", "game", "--", "-audio_on"],
        vec!["play", "game", "--audio", "--", "game.exe", "-audio_off"],
        vec!["play", "game", "--", "game.exe", "-audio_off", "arg"],
        vec!["play", "game", "--", "game.exe", "-audio_on", "-audio_off"],
        vec!["wine"],
        vec!["wine", "../other", "/bin/true"],
        vec!["wine", "story", "/bin/true", "extra"],
        vec!["cwd"],
        vec!["cwd", "../other", "game"],
        vec!["cwd", "story", "unknown"],
        vec!["cwd", "story", "game", "extra"],
        vec!["play"],
        vec!["attach", "extra"],
        vec!["status", "extra"],
        vec!["audio", "extra"],
        vec!["play", "story", "--audio", "--"],
        vec!["terminal", "--audio", "--", "xev"],
        vec!["doctor", "--audio", "extra"],
        vec!["play", "..", "--", "game.exe"],
        vec!["play", "a/b", "--", "game.exe"],
        vec!["play", "story", "--"],
        vec!["play", "story", "--size", "0x0", "--", "game.exe"],
        vec!["doctor", "unexpected"],
        vec!["headless", "--"],
        vec!["terminal", "--"],
        vec!["terminal", "--size", "0x0", "--", "xev"],
        vec!["headless", "--size", "0x0", "--", "xev"],
        vec!["headless", "--size", "1280x720\nexec false", "--", "xev"],
    ] {
        let output = Command::new(LOLI).args(args).output().unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(!output.stderr.is_empty());
    }
}

#[test]
fn list_reuses_existing_data_without_writing_or_starting_a_session() {
    let root = env::temp_dir().join(format!("loli-library-{}", std::process::id()));
    let old = root.join("gge");
    fs::create_dir_all(old.join("prefixes/雪")).unwrap();
    fs::create_dir_all(old.join("prefixes/first")).unwrap();
    fs::create_dir_all(old.join("games")).unwrap();
    for file in ["雪.toml", "second.toml", "-bad.toml", "temp.tmp"] {
        fs::write(old.join("games").join(file), []).unwrap();
    }
    let run = |args: &[&str]| {
        Command::new(LOLI)
            .env("XDG_DATA_HOME", &root)
            .env("PATH", "")
            .args(args)
            .output()
            .unwrap()
    };
    assert_eq!(run(&["list"]).stdout, "first\nsecond\n雪\n".as_bytes());
    assert!(!root.join("loli").exists());
    assert_eq!(run(&[]).stdout, run(&["--help"]).stdout);
    let menu = run(&["menu"]);
    assert_eq!(menu.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&menu.stderr).contains("SSH"));
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn wine_selection_is_per_game_and_never_falls_back_on_a_broken_setting() {
    let dir = env::temp_dir().join(format!("loli-wine-{}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    let run = |args: &[&str]| {
        Command::new(LOLI)
            .env("XDG_DATA_HOME", &dir)
            .args(args)
            .output()
            .unwrap()
    };
    let runner = dir.join("Wine 9 纯32位");
    symlink("/bin/true", &runner).unwrap();
    let game = dir.join("game.exe");
    fs::write(&game, b"not executable").unwrap();
    let path = runner.to_str().unwrap();
    let exe = game.to_str().unwrap();
    assert_eq!(run(&["cwd", "雪"]).stdout, b"default\n");
    assert!(run(&["cwd", "雪", "game"]).status.success());
    assert!(run(&["wine", "雪", path]).status.success());
    assert_eq!(run(&["cwd", "雪"]).stdout, b"C:\\Game\n");
    assert_eq!(run(&["cwd", "other"]).stdout, b"default\n");
    assert_eq!(run(&["wine", "other"]).stdout, b"wine\n");
    assert!(run(&["wine", "other", "/bin/false"]).status.success());
    for bad in ["relative/wine", exe, dir.to_str().unwrap()] {
        assert!(!run(&["wine", "雪", bad]).status.success());
    }
    assert_eq!(run(&["wine", "雪"]).stdout, format!("{path}\n").as_bytes());
    fs::remove_file(&runner).unwrap();
    let failed = run(&["play", "雪", "--", exe]);
    assert_eq!(failed.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&failed.stderr).contains(path));
    assert!(run(&["wine", "雪", "/bin/true"]).status.success());
    assert_eq!(run(&["wine", "雪"]).stdout, b"/bin/true\n");
    assert!(run(&["wine", "雪", "--reset"]).status.success());
    assert_eq!(run(&["wine", "雪"]).stdout, b"wine\n");
    assert_eq!(run(&["cwd", "雪"]).stdout, b"C:\\Game\n");
    assert!(run(&["cwd", "雪", "--reset"]).status.success());
    assert_eq!(run(&["cwd", "雪"]).stdout, b"default\n");
    assert_eq!(run(&["wine", "other"]).stdout, b"/bin/false\n");
    assert!(!dir.join("loli/prefixes").exists());
    fs::rename(dir.join("loli"), dir.join("gge")).unwrap();
    assert_eq!(run(&["wine", "other"]).stdout, b"/bin/false\n");
    fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn play_checks_only_the_selected_games_dependencies_and_rejects_invalid_settings() {
    let home = env::temp_dir().join(format!("loli-compat-{}", std::process::id()));
    let games = home.join("loli/games");
    fs::create_dir_all(&games).unwrap();
    let exe = home.join("story.exe");
    fs::write(&exe, []).unwrap();
    let launch = |id: &str| {
        Command::new(LOLI)
            .env("XDG_DATA_HOME", &home)
            .args(["play", id, "--"])
            .arg(&exe)
            .output()
            .unwrap()
    };
    let set = |compat: &str| {
        fs::write(
            games.join("first.toml"),
            format!("exe={exe:?}\nsize='960x540'\naudio=false\n[compat]\n{compat}\n"),
        )
        .unwrap()
    };
    set("requires='game:story.exe;server:/bin/sh;prefix:windows/system32/extra.dll'");
    let result = launch("first");
    assert_eq!(result.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&result.stderr).contains("extra.dll"));
    let other = launch("second");
    assert!(!String::from_utf8_lossy(&other.stderr).contains("extra.dll"));
    for (bad, reason) in [
        ("requires='server:lib/a.so'", "absolute"),
        ("requires='game:../secret'", "relative"),
        ("requires='prefix:/etc/passwd'", "relative"),
        ("codepage=999", "code page"),
        ("dlls='d3d9=n,invalid'", "DLL"),
        ("fonts='SimSun=A;simsun=B'", "duplicate"),
    ] {
        set(bad);
        let result = launch("first");
        assert_eq!(result.status.code(), Some(1));
        assert!(
            String::from_utf8_lossy(&result.stderr).contains(reason),
            "{result:?}"
        );
    }
    assert!(!home.join("loli/prefixes").exists());
    fs::remove_dir_all(home).unwrap();
}

#[test]
fn play_rejects_missing_game_before_opening_terminal() {
    let output = Command::new(LOLI)
        .args(["play", "nine", "--", "missing/game.exe"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("missing/game.exe"));
}

#[test]
fn play_audio_flags_select_server_capture_without_a_player() {
    let dir = env::temp_dir().join(format!("loli-sound-{}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    let game = dir.join("game.exe");
    fs::write(&game, []).unwrap();
    let run = |prefix: &[&str], suffix: &[&str]| {
        let output = Command::new(LOLI)
            .env("PATH", &dir)
            .env("XDG_DATA_HOME", &dir)
            .args(["play", "story"])
            .args(prefix)
            .arg("--")
            .arg(&game)
            .args(suffix)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        String::from_utf8(output.stderr).unwrap()
    };
    assert!(run(&[], &["-audio_off"]).contains("SSH"));
    assert!(run(&[], &["-audio_on"]).contains("pipewire"));
    assert!(run(&["--audio"], &[]).contains("pipewire"));
    fs::remove_dir_all(dir).unwrap();
}

#[test]
fn terminal_requires_interactive_stdio() {
    let output = Command::new(LOLI)
        .args(["terminal", "--", "xev"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert!(String::from_utf8_lossy(&output.stderr).contains("SSH"));
}

#[test]
fn doctor_checks_executable_files_without_starting_them() {
    let dir = env::temp_dir().join(format!("loli-doctor-{}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    let doctor = || {
        Command::new(LOLI)
            .arg("doctor")
            .env("PATH", &dir)
            .output()
            .unwrap()
    };
    for name in [
        "systemd-run",
        "systemctl",
        "sway",
        "Xwayland",
        "wayvnc",
        "farsee",
        "wine",
    ] {
        symlink("/bin/false", dir.join(name)).unwrap();
    }
    let ready = doctor();
    let audio = Command::new(LOLI)
        .args(["doctor", "--audio"])
        .env("PATH", &dir)
        .output()
        .unwrap();
    assert_eq!(audio.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&audio.stdout).contains("[MISSING] pipewire"));
    fs::remove_file(dir.join("wine")).unwrap();
    fs::remove_file(dir.join("farsee")).unwrap();
    fs::write(dir.join("farsee"), b"not executable").unwrap();
    let missing = doctor();
    fs::remove_dir_all(&dir).unwrap();

    assert!(ready.status.success());
    assert_eq!(
        String::from_utf8(ready.stdout)
            .unwrap()
            .matches("[OK]")
            .count(),
        7
    );
    assert_eq!(missing.status.code(), Some(1));
    let report = String::from_utf8(missing.stdout).unwrap();
    assert!(report.contains("[OK] Xwayland"));
    assert!(report.contains("[MISSING] wine"));
    assert!(report.contains("[MISSING] farsee"));
}
