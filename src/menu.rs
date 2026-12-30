use crate::{
    compat::Compat,
    headless, play,
    ui::{key, screen, style},
};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeSet,
    env, fs,
    io::{self, IsTerminal, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    process::ExitCode,
};

#[derive(Clone, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Game {
    exe: PathBuf,
    size: String,
    audio: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    args: Vec<String>,
    #[serde(default, skip_serializing_if = "Compat::is_default")]
    compat: Compat,
}

pub fn compatibility(root: &Path, id: &str) -> io::Result<Compat> {
    Ok(load(&config_path(root, id))?
        .map(|g| g.compat)
        .unwrap_or_default())
}

fn games(root: &Path) -> io::Result<Vec<String>> {
    let mut ids = BTreeSet::new();
    for folder in ["games", "prefixes", "proton"] {
        let entries = match fs::read_dir(root.join(folder)) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            result => result?,
        };
        for entry in entries {
            let entry = entry?;
            let name = entry.file_name();
            let Some(name) = name.to_str() else { continue };
            let id = if folder == "games" {
                let Some(id) = name.strip_suffix(".toml") else {
                    continue;
                };
                id
            } else if entry.file_type()?.is_dir() {
                name
            } else {
                continue;
            };
            if play::valid_id(id.as_ref()) {
                ids.insert(id.to_owned());
            }
        }
    }
    Ok(ids.into_iter().collect())
}

fn load(path: &Path) -> io::Result<Option<Game>> {
    match fs::symlink_metadata(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Ok(meta) if !meta.is_file() => {
            return Err(io::Error::other("Game config must be a regular file"));
        }
        result => result?,
    };
    let game: Game = toml::from_str(&fs::read_to_string(path)?)
        .map_err(|e| io::Error::other(format!("Invalid config for {}: {e}", path.display())))?;
    if !game.exe.is_absolute() || !headless::SIZES.contains(&game.size.as_str()) {
        return Err(io::Error::other(format!(
            "Invalid path or resolution in {}",
            path.display()
        )));
    }
    check_game_args(&game.args)?;
    game.compat.validate()?;
    Ok(Some(game))
}

fn save(path: &Path, previous: Option<&Game>, game: &Game) -> io::Result<()> {
    let dir = path.parent().unwrap();
    fs::create_dir_all(dir)?;
    let lock = fs::File::open(dir)?;
    lock.try_lock().map_err(io::Error::from)?;
    if load(path)?.as_ref() != previous {
        return Err(io::Error::other(
            "Another terminal changed this game. Select it again.",
        ));
    }
    write_toml(path, game)
}

pub fn write_toml(path: &Path, value: &impl Serialize) -> io::Result<()> {
    let text = toml::to_string(value).map_err(io::Error::other)?;
    let tmp = path.with_extension(format!("tmp-{}", std::process::id()));
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    let result = file
        .write_all(text.as_bytes())
        .and_then(|()| fs::rename(&tmp, path));
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}

pub fn interactive() -> bool {
    io::stdin().is_terminal() && io::stdout().is_terminal()
}

fn prompt(label: &str) -> io::Result<String> {
    Ok(read_line(label)?.trim().to_owned())
}

fn read_line(label: &str) -> io::Result<String> {
    print!("{label} > ");
    io::stdout().flush()?;
    let mut input = String::new();
    if io::stdin().read_line(&mut input)? == 0 {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    input.truncate(input.trim_end_matches(['\r', '\n']).len());
    Ok(input)
}

fn number<T>(items: &[T], input: &str) -> io::Result<usize> {
    input
        .parse::<usize>()
        .ok()
        .filter(|n| (1..=items.len()).contains(n))
        .map(|n| n - 1)
        .ok_or_else(|| io::Error::other("Enter a number from the list"))
}

fn choose_exe(root: &Path, id: &str, current: Option<&Path>) -> io::Result<Option<PathBuf>> {
    let page = screen(&format!("Executable  /  {id}"));
    if let Some(path) = current {
        println!("Current  {path:?}");
    }
    let mut link = root.join("prefixes").join(id).join("drive_c/Game");
    if !link.is_symlink() {
        link = root.join("proton").join(id).join("drive_c/Game");
    }
    let path = match fs::read_link(&link) {
        Ok(dir) => {
            let mut files = Vec::new();
            for item in fs::read_dir(&dir)? {
                let path = item?.path();
                if path
                    .extension()
                    .is_some_and(|e| e.eq_ignore_ascii_case("exe"))
                    && path.is_file()
                {
                    files.push(path);
                }
            }
            files.sort();
            if files.is_empty() {
                return Err(io::Error::other(format!(
                    "No EXE in the registered folder {dir:?}"
                )));
            }
            println!("Folder  {dir:?}");
            page.section("Executables");
            for (i, file) in files.iter().enumerate() {
                println!("{} {:?}", key(i + 1), file.file_name().unwrap());
            }
            let choice = prompt("Select a trusted EXE, Enter to cancel")?;
            if choice.is_empty() {
                return Ok(None);
            }
            files[number(&files, &choice)?].clone()
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            page.section("File location");
            println!("Enter the server path without quotes.");
            let exe = prompt("EXE path, Enter to cancel")?;
            if exe.is_empty() {
                return Ok(None);
            }
            PathBuf::from(exe)
        }
        Err(e) => return Err(e),
    };
    let exe = play::executable(path.as_os_str())?;
    if link.is_symlink() && exe.parent() != Some(fs::read_link(link)?.as_path()) {
        return Err(io::Error::other("EXE is outside the registered folder"));
    }
    Ok(Some(exe))
}

fn config_path(root: &Path, id: &str) -> PathBuf {
    root.join("games").join(format!("{id}.toml"))
}

fn details(root: &Path, id: &str) -> io::Result<()> {
    let path = config_path(root, id);
    let mut game = match load(&path)? {
        Some(game) => game,
        None => {
            let Some(exe) = choose_exe(root, id, None)? else {
                return Ok(());
            };
            let game = Game {
                exe,
                size: headless::SIZES[1].into(),
                audio: false,
                args: Vec::new(),
                compat: Compat::default(),
            };
            save(&path, None, &game)?;
            game
        }
    };
    loop {
        let page = screen(&format!("Game settings  /  {id}"));
        let cwd = play::game_cwd(id.as_ref())?;
        let wine = wine_label(id.as_ref());
        let region = game
            .compat
            .locale()
            .map(|locale| format!("{locale} / {}", game.compat.codepage))
            .unwrap_or_else(|| "Inherit".into());
        let args = if game.args.is_empty() {
            "None".into()
        } else {
            format!("{:?}", game.args)
        };
        page.section("Launch and display");
        page.field(
            1,
            "Executable",
            &game
                .exe
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .escape_debug()
                .to_string(),
        );
        page.field(2, "Resolution", &game.size);
        page.field(
            3,
            "Audio",
            if game.audio {
                "On / SSH stream"
            } else {
                "Muted"
            },
        );
        page.field(4, "Wine", &wine);
        page.field(5, "Work dir", if cwd { r"C:\Game" } else { "Default" });
        page.section("Compatibility");
        page.field(6, "Code page", &region);
        page.field(7, "Font map", &game.compat.fonts);
        page.field(8, "DLL order", &game.compat.dlls);
        page.field(9, "Libraries", &game.compat.requires);
        page.field(10, "Arguments", &args);
        page.field(11, "Manage", "Runtimes, libs, GPU");
        page.section("Testing and diagnostics");
        page.grid(&[
            ("C", "Auto-detect"),
            ("Y", "Apply best"),
            ("H", "Verify"),
            ("L", "Reports"),
            ("F", "Video and FPS"),
            ("0", "Reset settings"),
        ]);
        println!("\n{} Play    {} Back to library", key("P"), key("B"));
        println!("Changes are saved for the next launch.");
        let mut next = game.clone();
        match prompt("Select a setting or action")?
            .to_ascii_lowercase()
            .as_str()
        {
            "p" => return launch("play", Some(id), game.exe, game.size, game.args, game.audio),
            "b" | "" => return Ok(()),
            "1" => {
                if let Some(exe) = choose_exe(root, id, Some(&game.exe))? {
                    next.exe = exe;
                }
            }
            "2" => {
                if let Some(size) = resolution(Some(&game.size))? {
                    next.size = size;
                }
            }
            "3" => next.audio = !game.audio,
            "4" => {
                set_wine(id.as_ref())?;
            }
            key @ ("11" | "c" | "f" | "l" | "y" | "h" | "0") => {
                play::manage(root, Some(id), None, if key == "11" { "" } else { key })?;
                game = load(&path)?.ok_or_else(|| io::Error::other("Game config removed"))?;
                continue;
            }
            "5" => play::set_game_cwd(id.as_ref(), !cwd)?,
            "10" => {
                next.args = arguments(&game.args)?;
                check_game_args(&next.args)?;
            }
            key @ ("6" | "7" | "8" | "9") => {
                let (title, current, hint) = match key {
                    "6" => (
                        "Locale and code page",
                        &region,
                        "936 Chinese (SC)   932 Japanese\n950 Chinese (TC)   949 Korean\n1252 Western European",
                    ),
                    "7" => (
                        "Font map",
                        &game.compat.fonts,
                        "Missing font=Installed font family\nSimSun=Noto Serif CJK SC",
                    ),
                    "8" => (
                        "DLL order",
                        &game.compat.dlls,
                        "n native   b builtin\nd3d9=n,b;dinput8=b",
                    ),
                    _ => (
                        "Libraries",
                        &game.compat.requires,
                        "game:plugin/a.dll\nprefix:windows/system32/b.dll\nserver:/opt/lib/a.so",
                    ),
                };
                let page = screen(&format!("{title}  /  {id}"));
                println!(
                    "Current  {}",
                    if current.is_empty() {
                        "Not set"
                    } else {
                        current
                    }
                );
                page.section("Format");
                println!("{hint}");
                if key != "6" {
                    println!("Separate entries with semicolons.");
                }
                println!("\n--reset clears this field. Enter cancels.");
                let value = prompt("New value")?;
                if value.is_empty() {
                    continue;
                }
                let value = if value == "--reset" {
                    String::new()
                } else {
                    value
                };
                match key {
                    "6" => {
                        next.compat.codepage = if value.is_empty() {
                            0
                        } else {
                            value
                                .parse()
                                .map_err(|_| io::Error::other("Enter a numeric code page"))?
                        }
                    }
                    "7" => next.compat.fonts = value,
                    "8" => next.compat.dlls = value,
                    _ => next.compat.requires = value,
                }
                next.compat.validate()?;
            }
            _ => return Err(io::Error::other("Invalid action")),
        }
        if game != next {
            save(&path, Some(&game), &next)?;
            game = next;
        }
    }
}

fn resolution(current: Option<&str>) -> io::Result<Option<String>> {
    let page = screen("Resolution");
    page.section("Display size");
    for (i, size) in headless::SIZES.iter().enumerate() {
        let mark = if Some(*size) == current {
            "  Current"
        } else {
            ""
        };
        println!("{} {size}{mark}", key(i + 1));
    }
    let choice = prompt("Resolution number, Enter to cancel")?;
    if choice.is_empty() {
        return Ok(None);
    }
    Ok(Some(
        headless::SIZES[number(&headless::SIZES, &choice)?].into(),
    ))
}

fn arguments(current: &[String]) -> io::Result<Vec<String>> {
    let page = screen("Arguments");
    if !current.is_empty() {
        page.section("Current arguments");
        for arg in current {
            println!("{arg:?}");
        }
    }
    page.section("Enter arguments");
    println!(
        "One per line, no quotes. Spaces kept.\nBlank line ends input. Enter alone clears all."
    );
    let mut args = Vec::new();
    loop {
        let arg = read_line("Argument")?;
        if arg.is_empty() {
            return Ok(args);
        }
        args.push(arg);
    }
}

fn check_game_args(args: &[String]) -> io::Result<()> {
    if args
        .iter()
        .any(|arg| matches!(arg.as_str(), "-audio_on" | "-audio_off"))
    {
        return Err(io::Error::other("Use game setting 3 to change audio"));
    }
    Ok(())
}

fn launch(
    mode: &str,
    id: Option<&str>,
    exe: PathBuf,
    size: String,
    args: Vec<String>,
    audio: bool,
) -> io::Result<()> {
    let mut command: Vec<std::ffi::OsString> = id.into_iter().map(Into::into).collect();
    command.extend([
        "--size".into(),
        size.into(),
        "--".into(),
        exe.into_os_string(),
    ]);
    command.extend(args.into_iter().map(std::ffi::OsString::from));
    if id.is_some() {
        command.push(if audio { "-audio_on" } else { "-audio_off" }.into());
    }
    session(mode, command)
}

fn game_id() -> io::Result<Option<String>> {
    println!("Use letters, digits, _ or -.");
    let id = prompt("Game ID, Enter to cancel")?;
    if id.is_empty() {
        return Ok(None);
    }
    if !play::valid_id(id.as_ref()) {
        return Err(io::Error::other(
            "Game IDs allow letters, digits, _ and -. Do not start with -.",
        ));
    }
    Ok(Some(id))
}

fn temporary(mode: &str) -> io::Result<()> {
    let id = if mode == "play" {
        let Some(id) = game_id()? else {
            return Ok(());
        };
        println!(
            "Reuse this ID's prefix, Wine and compatibility settings. Library settings stay unchanged."
        );
        Some(id)
    } else {
        println!("Run a trusted server program for this session only.");
        None
    };
    let exe = prompt(if id.is_some() {
        "Server EXE path, Enter to cancel"
    } else {
        "Linux program or path, Enter to cancel"
    })?;
    if exe.is_empty() {
        return Ok(());
    }
    let Some(size) = resolution(None)? else {
        return Ok(());
    };
    let args = arguments(&[])?;
    let audio = if id.is_some() {
        check_game_args(&args)?;
        let page = screen("Audio");
        page.section("Audio mode");
        page.grid(&[("1", "Muted"), ("2", "SSH stream")]);
        match prompt("Select mode, Enter to cancel")?.as_str() {
            "1" => false,
            "2" => true,
            "" => return Ok(()),
            _ => return Err(io::Error::other("Enter 1 or 2")),
        }
    } else {
        false
    };
    launch(mode, id.as_deref(), exe.into(), size, args, audio)
}

fn tools(root: &Path) -> io::Result<()> {
    let page = screen("Tools and help");
    let checks = [
        ("1", "System check"),
        ("2", "Check audio too"),
        ("8", "Session details"),
    ];
    let launchers = [
        ("3", "Terminal app"),
        ("4", "Headless app"),
        ("5", "Quick play"),
    ];
    let settings = [
        ("6", "Wine and paths"),
        ("7", "All game IDs"),
        ("9", "Help / version"),
    ];
    page.section("Diagnostics");
    page.grid(&checks);
    page.section("Run once");
    page.grid(&launchers);
    page.section("Management and help");
    page.grid(&settings);
    println!("\n{} Back to library", key("B"));
    let choice = prompt("Select a tool")?;
    if matches!(choice.as_str(), "b" | "B" | "") {
        return Ok(());
    }
    let (_, title) = checks
        .into_iter()
        .chain(launchers)
        .chain(settings)
        .find(|(k, _)| *k == choice)
        .ok_or_else(|| io::Error::other("Invalid action"))?;
    let page = screen(title);
    match choice.as_str() {
        "1" | "2" => {
            page.section("Server components");
            let result = crate::doctor::check(choice == "2", |name, path| {
                if let Some(file) = path {
                    println!("{} {name:<15} {}", style("[OK]", "32"), file.display());
                } else {
                    println!("{} {name}", style("[Missing]", "1;33"));
                }
            });
            if result != ExitCode::SUCCESS {
                println!("\n{} Install missing components in Runtimes.", key("V"));
            }
        }
        "3" => return temporary("terminal"),
        "4" => return temporary("headless"),
        "5" => return temporary("play"),
        "6" => {
            let Some(id) = game_id()? else {
                return Ok(());
            };
            let cwd = play::game_cwd(id.as_ref())?;
            page.section(&id);
            println!("Wine      {}", wine_label(id.as_ref()));
            println!("Work dir  {}", if cwd { r"C:\Game" } else { "Default" });
            page.section("Change settings");
            page.grid(&[("4", "Set Wine"), ("5", "Switch folder")]);
            match prompt("Select action, Enter to go back")?.as_str() {
                "4" => {
                    if !set_wine(id.as_ref())? {
                        return Ok(());
                    }
                }
                "5" => play::set_game_cwd(id.as_ref(), !cwd)?,
                "" => return Ok(()),
                _ => return Err(io::Error::other("Invalid action")),
            }
            println!("{}", style("Settings saved.", "32"));
        }
        "7" => {
            let ids = games(root)?;
            page.section(&format!("{} total", ids.len()));
            for id in ids {
                println!("{id}");
            }
        }
        "8" => {
            page.section("Session");
            println!("{}", status(true)?);
        }
        "9" => {
            println!(
                "LOLI Offers Literature Anywhere  v{}",
                env!("CARGO_PKG_VERSION")
            );
            page.section("Library");
            page.grid(&[
                ("A", "Add game"),
                ("R", "Resume"),
                ("M", "Connect player"),
                ("V", "Runtimes"),
                ("C", "Compatibility"),
                ("F", "Video and FPS"),
            ]);
            page.section("Game settings");
            page.grid(&[
                ("11", "Compatibility"),
                ("C", "Auto-detect"),
                ("L", "Reports"),
                ("Y", "Apply best"),
                ("H", "Verify"),
                ("0", "Reset settings"),
            ]);
            page.section("Play and audio");
            println!(
                "Press Ctrl+] then q to detach and keep the session.\nAudio requires a separate SSH channel and player."
            );
            if !prompt("\n[D] Commands, Enter for library")?.eq_ignore_ascii_case("d") {
                return Ok(());
            }
            screen("Commands");
            println!("{}", crate::HELP);
        }
        _ => unreachable!(),
    }
    prompt("\nPress Enter for library")?;
    Ok(())
}

fn wine_label(id: &std::ffi::OsStr) -> String {
    play::wine(id)
        .map(|p| p.to_string_lossy().escape_debug().to_string())
        .unwrap_or_else(|e| e.to_string())
}

fn set_wine(id: &std::ffi::OsStr) -> io::Result<bool> {
    let page = screen(&format!("Wine  /  {}", id.to_string_lossy()));
    println!("Current  {}", wine_label(id));
    page.section("Change version");
    println!("Absolute path, or --reset for default.");
    let value = prompt("Wine path, Enter to cancel")?;
    if value.is_empty() {
        return Ok(false);
    }
    play::set_wine(id, value.as_ref())?;
    Ok(true)
}

fn session(mode: &str, args: Vec<std::ffi::OsString>) -> io::Result<()> {
    screen(match mode {
        "play" => "Play",
        "attach" => "Resume",
        "headless" => "Headless app",
        _ => "Terminal app",
    });
    if headless::run(mode, args) != ExitCode::SUCCESS {
        prompt("Action failed. Press Enter to go back")?;
    } else if mode == "headless" {
        prompt("Finished. Press Enter to go back")?;
    }
    Ok(())
}

fn status(detailed: bool) -> io::Result<String> {
    // After Wine exits, systemd may still be releasing the one active service slot.
    let mut result = headless::status_command().output()?;
    for _ in 0..20 {
        if !result
            .stdout
            .split(|b| *b == b'\n')
            .any(|line| line == b"ActiveState=deactivating")
        {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
        result = headless::status_command().output()?;
    }
    if !result.status.success() {
        return Err(io::Error::other(
            String::from_utf8_lossy(&result.stderr).into_owned(),
        ));
    }
    let text = String::from_utf8_lossy(&result.stdout);
    let field = |key| {
        text.lines()
            .find_map(|line| line.strip_prefix(key))
            .unwrap_or("")
    };
    let message = match field("ActiveState=") {
        "inactive" => "No game running".into(),
        "active" => format!("Running  {}", field("StatusText=")),
        state => format!("Session status  {state}"),
    };
    if detailed {
        Ok(format!("{message}\n\n{}", text.trim_end()))
    } else {
        Ok(message)
    }
}

fn library(root: &Path) -> io::Result<()> {
    let mut page = 0;
    let mut notice = String::new();
    const PAGE: usize = 8;
    loop {
        let ids = games(root)?;
        let pages = ids.len().div_ceil(PAGE).max(1);
        page = page.min(pages - 1);
        let visible = &ids[page * PAGE..ids.len().min((page + 1) * PAGE)];
        let ui = screen("Library");
        match status(false) {
            Ok(state) => println!("Session  {state}"),
            Err(e) => println!("{} {e}", style("Cannot read session", "33")),
        }
        ui.section(&format!(
            "Games  {}    Page {}/{}",
            ids.len(),
            page + 1,
            pages
        ));
        if ids.is_empty() {
            println!("Empty library. Press {} to add a game.", key("A"));
        }
        for (i, id) in visible.iter().enumerate() {
            let summary = match load(&config_path(root, id)) {
                Ok(Some(game)) => format!(
                    "{:<9}  {}",
                    game.size,
                    if game.audio { "Sound" } else { "Muted" }
                ),
                Ok(None) => style("Select EXE", "33"),
                Err(_) => style("Invalid config", "33"),
            };
            ui.game(i + 1, id, &summary);
        }
        if pages > 1 {
            ui.grid(&[("N", "Next page"), ("P", "Previous page")]);
        }
        ui.section("Games and sessions");
        ui.grid(&[
            ("A", "Add game"),
            ("R", "Resume"),
            ("M", "Connect player"),
            ("V", "Runtimes"),
            ("C", "Compatibility"),
            ("F", "Video and FPS"),
        ]);
        ui.section("Menu");
        ui.grid(&[
            ("T", "Tools and help"),
            ("Enter", "Refresh"),
            ("Q", "Exit menu"),
        ]);
        println!("Ctrl+] then q: leave the game running.");
        if !notice.is_empty() {
            println!("{}", style(&notice, "1;33"));
        }
        let choice = prompt("Select a game or action")?;
        notice.clear();
        let result = match choice.to_ascii_lowercase().as_str() {
            "q" => return Ok(()),
            "r" => session("attach", vec![]),
            "t" => tools(root),
            "v" => play::manage(root, None, None, ""),
            key @ ("c" | "f") => {
                ui.section(if key == "c" {
                    "Compatibility"
                } else {
                    "Video and FPS"
                });
                let input = prompt("Game number on this page, Enter to cancel")?;
                if input.is_empty() {
                    continue;
                }
                number(visible, &input).and_then(|i| {
                    let id = &visible[i];
                    if !config_path(root, id).is_file() {
                        return details(root, id);
                    }
                    play::manage(root, Some(id), None, if key == "f" { "f" } else { "" })
                })
            }
            "m" => {
                let page = screen("Connect player");
                match crate::audio::connect_player() {
                    Ok(()) => println!(
                        "{}",
                        style("Player notified. Close it to disconnect.", "32")
                    ),
                    Err(e) => {
                        println!("{}", style(e, "33"));
                        page.section("SSH audio stream");
                        println!(
                            "Open another terminal on your device.\nReplace player@server with your SSH login."
                        );
                        println!(
                            "ssh -T player@server loli menu | ffplay -nodisp -autoexit -f ogg pipe:0"
                        );
                        println!(
                            "\nWhen the player is waiting, select {} in the library.",
                            key("M")
                        );
                    }
                }
                prompt("Press Enter for library")?;
                Ok(())
            }
            "" => continue,
            "n" if page + 1 < pages => {
                page += 1;
                continue;
            }
            "p" if page > 0 => {
                page -= 1;
                continue;
            }
            "a" => {
                screen("Add game").section("Register game");
                game_id().and_then(|id| match id {
                    None => Ok(()),
                    Some(id) if ids.contains(&id) => Err(io::Error::other(
                        "ID already exists. Select it from the list.",
                    )),
                    Some(id) => details(root, &id),
                })
            }
            _ => number(visible, &choice).and_then(|i| details(root, &visible[i])),
        };
        if let Err(error) = result {
            if error.kind() == io::ErrorKind::UnexpectedEof {
                return Err(error);
            }
            notice = error
                .to_string()
                .chars()
                .filter(|c| !c.is_control())
                .collect();
        }
    }
}

fn list(root: &Path) -> io::Result<()> {
    for id in games(root)? {
        println!("{id}");
    }
    Ok(())
}

pub fn run(mode: &str) -> io::Result<()> {
    let root = play::data_home()?;
    if mode == "list" {
        return list(&root);
    }
    if !interactive() {
        if env::var_os("SSH_CONNECTION").is_some()
            && !io::stdin().is_terminal()
            && !io::stdout().is_terminal()
        {
            headless::game_dir()
                .and_then(|dir| crate::audio::stream(dir, true))
                .map_err(|e| {
                    io::Error::other(format!(
                        "SSH audio stream: {e}. Use ssh -t for the interactive menu"
                    ))
                })?;
            return Ok(());
        }
        return Err(io::Error::other(
            "Menu requires a terminal. For SSH, use ssh -t",
        ));
    }
    match library(&root) {
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => Ok(()),
        result => result,
    }
}
