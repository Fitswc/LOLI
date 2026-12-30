use crate::ui::{fmt_ui, tr};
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
            return Err(io::Error::other(tr(
                "Game config must be a regular file",
                "游戏配置必须是普通文件",
            )));
        }
        result => result?,
    };
    let game: Game = toml::from_str(&fs::read_to_string(path)?).map_err(|e| {
        io::Error::other(fmt_ui!(
            "Invalid config for {}: {e}",
            "{} 配置无效：{e}",
            path.display()
        ))
    })?;
    if !game.exe.is_absolute() || !headless::SIZES.contains(&game.size.as_str()) {
        return Err(io::Error::other(fmt_ui!(
            "Invalid path or resolution in {}",
            "{} 中的路径或分辨率无效",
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
        return Err(io::Error::other(tr(
            "Another terminal changed this game. Select it again.",
            "另一终端已修改该游戏，请重新选择",
        )));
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
        .ok_or_else(|| io::Error::other(tr("Enter a number from the list", "请输入列表中的编号")))
}

fn choose_exe(root: &Path, id: &str, current: Option<&Path>) -> io::Result<Option<PathBuf>> {
    let page = screen(&fmt_ui!("Executable  /  {id}", "启动程序  /  {id}"));
    if let Some(path) = current {
        println!("{}", fmt_ui!("Current  {path:?}", "当前  {path:?}"));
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
                return Err(io::Error::other(fmt_ui!(
                    "No EXE in the registered folder {dir:?}",
                    "绑定目录 {dir:?} 没有 EXE"
                )));
            }
            println!("{}", fmt_ui!("Folder  {dir:?}", "绑定目录  {dir:?}"));
            page.section(tr("Executables", "可选程序"));
            for (i, file) in files.iter().enumerate() {
                println!("{} {:?}", key(i + 1), file.file_name().unwrap());
            }
            let choice = prompt(tr(
                "Select a trusted EXE, Enter to cancel",
                "选择可信的启动程序，回车取消",
            ))?;
            if choice.is_empty() {
                return Ok(None);
            }
            files[number(&files, &choice)?].clone()
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            page.section(tr("File location", "文件位置"));
            println!(
                "{}",
                tr(
                    "Enter the server path without quotes.",
                    "请输入服务器上的路径，无需引号。"
                )
            );
            let exe = prompt(tr("EXE path, Enter to cancel", "EXE 路径，回车取消"))?;
            if exe.is_empty() {
                return Ok(None);
            }
            PathBuf::from(exe)
        }
        Err(e) => return Err(e),
    };
    let exe = play::executable(path.as_os_str())?;
    if link.is_symlink() && exe.parent() != Some(fs::read_link(link)?.as_path()) {
        return Err(io::Error::other(tr(
            "EXE is outside the registered folder",
            "启动程序不在此 ID 绑定的目录中",
        )));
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
    let mut advanced = false;
    loop {
        let page = screen(&format!(
            "{}  /  {id}",
            if advanced {
                tr("Advanced settings", "高级设置")
            } else {
                tr("Game", "游戏")
            }
        ));
        let cwd = play::game_cwd(id.as_ref())?;
        let wine = wine_label(id.as_ref());
        let region = game
            .compat
            .locale()
            .map(|locale| format!("{locale} / {}", game.compat.codepage))
            .unwrap_or_else(|| tr("Inherit", "继承启动环境").into());
        if advanced {
            let args = if game.args.is_empty() {
                tr("None", "无").into()
            } else {
                format!("{:?}", game.args)
            };
            page.section(tr("Launch and display", "启动与显示"));
            page.field(
                1,
                tr("Executable", "启动程序"),
                &game
                    .exe
                    .file_name()
                    .unwrap_or_default()
                    .to_string_lossy()
                    .escape_debug()
                    .to_string(),
            );
            page.field(2, tr("Resolution", "分辨率"), &game.size);
            page.field(
                3,
                tr("Audio", "声音"),
                if game.audio {
                    tr("On / SSH stream", "开启 / SSH 音频流")
                } else {
                    tr("Muted", "静音")
                },
            );
            page.field(4, "Wine", &wine);
            page.field(
                5,
                tr("Work dir", "工作目录"),
                if cwd {
                    r"C:\Game"
                } else {
                    tr("Default", "默认")
                },
            );
            page.section(tr("Compatibility", "兼容性管理"));
            page.field(6, tr("Code page", "区域代码页"), &region);
            page.field(7, tr("Font map", "字体映射"), &game.compat.fonts);
            page.field(8, tr("DLL order", "DLL 顺序"), &game.compat.dlls);
            page.field(9, tr("Libraries", "运行库依赖"), &game.compat.requires);
            page.field(10, tr("Arguments", "启动参数"), &args);
            page.field(
                11,
                tr("Manage", "管理"),
                tr("Runtimes, libs, GPU", "运行时、依赖与图形"),
            );
            page.section(tr("Testing and diagnostics", "试配与诊断"));
            page.grid(&[
                ("C", tr("Auto-detect", "自动寻找配置")),
                ("Y", tr("Apply best", "应用推荐")),
                ("H", tr("Verify", "人工验收")),
                ("L", tr("Reports", "诊断记录")),
                ("F", tr("Video and FPS", "视频与帧率")),
                ("0", tr("Reset settings", "恢复默认配置")),
            ]);
            println!(
                "{}",
                fmt_ui!(
                    "\n{} Play    {} Back to game",
                    "\n{} 启动游戏    {} 返回游戏页",
                    key("P"),
                    key("B")
                )
            );
            println!(
                "{}",
                tr(
                    "Changes are saved for the next launch.",
                    "设置即时保存，下次启动生效。"
                )
            );
        } else {
            page.section(tr("Play", "游玩"));
            println!("{}  {}", key("P"), tr("Start game", "启动游戏"));
            page.section(tr("Picture and sound", "画面与声音"));
            page.field(2, tr("Resolution", "分辨率"), &game.size);
            page.field(
                3,
                tr("Audio", "声音"),
                if game.audio {
                    tr("On / SSH stream", "开启 / SSH 音频流")
                } else {
                    tr("Muted", "静音")
                },
            );
            page.section(tr("Setup", "设置"));
            println!("Wine  {wine}");
            println!(
                "{}  {}",
                tr("Compatibility", "兼容设置"),
                if game.compat == Compat::default() {
                    tr("Default", "默认")
                } else {
                    tr("Custom", "自定义")
                }
            );
            page.grid(&[
                ("C", tr("Auto-detect", "自动寻找配置")),
                ("F", tr("Video and FPS", "视频与帧率")),
                ("X", tr("Advanced", "高级设置")),
                ("E", tr("Environment", "运行环境")),
                ("B", tr("Back", "返回游戏库")),
            ]);
        }
        let mut next = game.clone();
        match prompt(tr("Select a setting or action", "输入编号修改，或输入操作"))?
            .to_ascii_lowercase()
            .as_str()
        {
            "x" => {
                advanced = !advanced;
                continue;
            }
            "b" | "" if advanced => {
                advanced = false;
                continue;
            }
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
            key @ ("11" | "c" | "f" | "l" | "y" | "h" | "0" | "e") => {
                play::manage(
                    root,
                    Some(id),
                    None,
                    match key {
                        "11" => "",
                        "e" => "prefix",
                        _ => key,
                    },
                )?;
                game = load(&path)?
                    .ok_or_else(|| io::Error::other(tr("Game config removed", "游戏配置已移除")))?;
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
                        tr("Locale and code page", "区域与代码页"),
                        &region,
                        tr(
                            "936 Chinese (SC)   932 Japanese\n950 Chinese (TC)   949 Korean\n1252 Western European",
                            "936 简中   932 日文   950 繁中\n949 韩文   1252 西文",
                        ),
                    ),
                    "7" => (
                        tr("Font map", "字体映射"),
                        &game.compat.fonts,
                        tr(
                            "Missing font=Installed font family\nSimSun=Noto Serif CJK SC",
                            "缺失字体=已安装字体的英文族名\nSimSun=Noto Serif CJK SC",
                        ),
                    ),
                    "8" => (
                        tr("DLL order", "DLL 顺序"),
                        &game.compat.dlls,
                        tr(
                            "n native   b builtin\nd3d9=n,b;dinput8=b",
                            "n 原生   b 内置\nd3d9=n,b;dinput8=b",
                        ),
                    ),
                    _ => (
                        tr("Libraries", "运行库依赖"),
                        &game.compat.requires,
                        "game:plugin/a.dll\nprefix:windows/system32/b.dll\nserver:/opt/lib/a.so",
                    ),
                };
                let page = screen(&format!("{title}  /  {id}"));
                println!(
                    "{}",
                    fmt_ui!(
                        "Current  {}",
                        "当前  {}",
                        if current.is_empty() {
                            tr("Not set", "未设置")
                        } else {
                            current
                        }
                    )
                );
                page.section(tr("Format", "输入格式"));
                println!("{hint}");
                if key != "6" {
                    println!(
                        "{}",
                        tr("Separate entries with semicolons.", "多项用英文分号分隔。")
                    );
                }
                println!(
                    "{}",
                    tr(
                        "\n--reset clears this field. Enter cancels.",
                        "\n--reset 清除此项，回车取消。"
                    )
                );
                let value = prompt(tr("New value", "新设置"))?;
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
                            value.parse().map_err(|_| {
                                io::Error::other(tr(
                                    "Enter a numeric code page",
                                    "请输入代码页编号",
                                ))
                            })?
                        }
                    }
                    "7" => next.compat.fonts = value,
                    "8" => next.compat.dlls = value,
                    _ => next.compat.requires = value,
                }
                next.compat.validate()?;
            }
            _ => return Err(io::Error::other(tr("Invalid action", "操作无效"))),
        }
        if game != next {
            save(&path, Some(&game), &next)?;
            game = next;
        }
    }
}

fn resolution(current: Option<&str>) -> io::Result<Option<String>> {
    let page = screen(tr("Resolution", "分辨率"));
    page.section(tr("Display size", "显示尺寸"));
    for (i, size) in headless::SIZES.iter().enumerate() {
        let mark = if Some(*size) == current {
            tr("  Current", "  当前")
        } else {
            ""
        };
        println!("{} {size}{mark}", key(i + 1));
    }
    let choice = prompt(tr(
        "Resolution number, Enter to cancel",
        "分辨率编号，回车取消",
    ))?;
    if choice.is_empty() {
        return Ok(None);
    }
    Ok(Some(
        headless::SIZES[number(&headless::SIZES, &choice)?].into(),
    ))
}

fn arguments(current: &[String]) -> io::Result<Vec<String>> {
    let page = screen(tr("Arguments", "启动参数"));
    if !current.is_empty() {
        page.section(tr("Current arguments", "当前参数"));
        for arg in current {
            println!("{arg:?}");
        }
    }
    page.section(tr("Enter arguments", "输入参数"));
    println!(
        "{}",
        tr(
            "One per line, no quotes. Spaces kept.\nBlank line ends input. Enter alone clears all.",
            "每行一个，保留空格，无需引号。\n空行结束，直接回车表示不带参数。"
        )
    );
    let mut args = Vec::new();
    loop {
        let arg = read_line(tr("Argument", "参数"))?;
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
        return Err(io::Error::other(tr(
            "Use game setting 3 to change audio",
            "声音开关请使用游戏设置 3",
        )));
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
    println!(
        "{}",
        tr(
            "Use letters, digits, _ or -.",
            "使用字母、数字、下划线或连字符。"
        )
    );
    let id = prompt(tr("Game ID, Enter to cancel", "游戏 ID，回车取消"))?;
    if id.is_empty() {
        return Ok(None);
    }
    if !play::valid_id(id.as_ref()) {
        return Err(io::Error::other(tr(
            "Game IDs allow letters, digits, _ and -. Do not start with -.",
            "ID 仅限字母、数字、下划线和连字符，不能以连字符开头",
        )));
    }
    Ok(Some(id))
}

fn temporary(mode: &str) -> io::Result<()> {
    let id = if mode == "play" {
        let Some(id) = game_id()? else {
            return Ok(());
        };
        println!(
            "{}",
            tr(
                "Reuse this ID's prefix, Wine and compatibility settings. Library settings stay unchanged.",
                "沿用该 ID 的 Prefix、Wine 和兼容设置，不改写游戏库启动配置。"
            )
        );
        Some(id)
    } else {
        println!(
            "{}",
            tr(
                "Run a trusted server program for this session only.",
                "此程序仅在本次会话运行。请使用可信的服务端程序。"
            )
        );
        None
    };
    let exe = prompt(if id.is_some() {
        tr(
            "Server EXE path, Enter to cancel",
            "服务器 EXE 路径，回车取消",
        )
    } else {
        tr(
            "Linux program or path, Enter to cancel",
            "Linux 程序名或路径，回车取消",
        )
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
        let page = screen(tr("Audio", "声音"));
        page.section(tr("Audio mode", "音频模式"));
        page.grid(&[
            ("1", tr("Muted", "静音")),
            ("2", tr("SSH stream", "独立音频流")),
        ]);
        match prompt(tr("Select mode, Enter to cancel", "选择模式，回车取消"))?.as_str() {
            "1" => false,
            "2" => true,
            "" => return Ok(()),
            _ => return Err(io::Error::other(tr("Enter 1 or 2", "请输入 1 或 2"))),
        }
    } else {
        false
    };
    launch(mode, id.as_deref(), exe.into(), size, args, audio)
}

fn tools(root: &Path) -> io::Result<()> {
    let page = screen(tr("Tools and help", "工具与帮助"));
    let checks = [
        ("1", tr("System check", "环境检查")),
        ("2", tr("Check audio too", "含音频检查")),
        ("8", tr("Session details", "会话详细状态")),
    ];
    let launchers = [
        ("3", tr("Terminal app", "终端运行程序")),
        ("4", tr("Headless app", "无头运行程序")),
        ("5", tr("Quick play", "临时启动游戏")),
    ];
    let settings = [
        ("V", tr("Runtimes", "运行时与依赖")),
        ("E", tr("Environments", "运行环境")),
        ("6", tr("Wine and paths", "Wine 与目录")),
        ("7", tr("All game IDs", "全部游戏 ID")),
        ("9", tr("Help / version", "帮助与版本")),
    ];
    page.section(tr("Diagnostics", "诊断"));
    page.grid(&checks);
    page.section(tr("Run once", "临时运行"));
    page.grid(&launchers);
    page.section(tr("Management and help", "管理与帮助"));
    page.grid(&settings);
    println!(
        "{}",
        fmt_ui!("\n{} Back to library", "\n{} 返回游戏库", key("B"))
    );
    let choice = prompt(tr("Select a tool", "选择工具"))?.to_ascii_uppercase();
    if matches!(choice.as_str(), "b" | "B" | "") {
        return Ok(());
    }
    let (_, title) = checks
        .into_iter()
        .chain(launchers)
        .chain(settings)
        .find(|(k, _)| *k == choice)
        .ok_or_else(|| io::Error::other(tr("Invalid action", "操作无效")))?;
    let page = screen(title);
    match choice.as_str() {
        "1" | "2" => {
            page.section(tr("Server components", "服务器组件"));
            let result = crate::doctor::check(choice == "2", |name, path| {
                if let Some(file) = path {
                    println!(
                        "{} {name:<15} {}",
                        style(tr("[OK]", "[可用]"), "32"),
                        file.display()
                    );
                } else {
                    println!("{} {name}", style(tr("[Missing]", "[缺失]"), "1;33"));
                }
            });
            if result != ExitCode::SUCCESS {
                println!(
                    "{}",
                    fmt_ui!(
                        "\n{} Install missing components in Runtimes.",
                        "\n{} 在运行时管理中安装缺失组件。",
                        key("V")
                    )
                );
            }
        }
        "V" => return play::manage(root, None, None, ""),
        "E" => return play::manage(root, None, None, "prefix"),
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
            println!(
                "{}",
                fmt_ui!(
                    "Work dir  {}",
                    "工作目录  {}",
                    if cwd {
                        r"C:\Game"
                    } else {
                        tr("Default", "默认")
                    }
                )
            );
            page.section(tr("Change settings", "更改设置"));
            page.grid(&[
                ("4", tr("Set Wine", "设置 Wine")),
                ("5", tr("Switch folder", "切换工作目录")),
            ]);
            match prompt(tr("Select action, Enter to go back", "选择操作，回车返回"))?.as_str()
            {
                "4" => {
                    if !set_wine(id.as_ref())? {
                        return Ok(());
                    }
                }
                "5" => play::set_game_cwd(id.as_ref(), !cwd)?,
                "" => return Ok(()),
                _ => return Err(io::Error::other(tr("Invalid action", "操作无效"))),
            }
            println!("{}", style(tr("Settings saved.", "设置已保存。"), "32"));
        }
        "7" => {
            let ids = games(root)?;
            page.section(&fmt_ui!("{} total", "共 {} 款", ids.len()));
            for id in ids {
                println!("{id}");
            }
        }
        "8" => {
            page.section(tr("Session", "当前会话"));
            let current = status()?;
            println!("{}\n\n{}", current.message, current.details);
        }
        "9" => {
            println!(
                "LOLI Offers Literature Anywhere  v{}",
                env!("CARGO_PKG_VERSION")
            );
            page.section(tr("Library", "游戏库"));
            page.grid(&[
                ("A", tr("Add game", "添加游戏")),
                ("R", tr("Resume", "恢复会话")),
                ("S", tr("End game", "结束游戏")),
                ("T E", tr("Environments", "运行环境")),
                ("M", tr("Connect player", "连接播放器")),
                ("V", tr("Runtimes", "运行时与依赖")),
                ("C", tr("Compatibility", "兼容性管理")),
                ("F", tr("Video and FPS", "视频与帧率")),
            ]);
            page.section(tr("Game settings", "游戏设置"));
            page.grid(&[
                ("X", tr("Advanced", "高级设置")),
                ("E", tr("Environment", "运行环境")),
                ("11", tr("Compatibility", "兼容性管理")),
                ("C", tr("Auto-detect", "自动寻找配置")),
                ("L", tr("Reports", "诊断记录")),
                ("Y", tr("Apply best", "应用推荐")),
                ("H", tr("Verify", "人工验收")),
                ("0", tr("Reset settings", "恢复默认配置")),
            ]);
            page.section(tr("Play and audio", "游玩与音频"));
            println!(
                "{}",
                tr(
                    "Press Ctrl+] then q to detach and keep the session.\nAudio requires a separate SSH channel and player.",
                    "先按 Ctrl+] 再按 q，断开并保留会话。\n有声模式需要独立 SSH 通道和播放器。"
                )
            );
            if !prompt(tr(
                "\n[D] Commands, Enter for library",
                "\n[D] 命令参考，回车返回游戏库",
            ))?
            .eq_ignore_ascii_case("d")
            {
                return Ok(());
            }
            screen(tr("Commands", "命令参考"));
            println!("{}", crate::menu_help());
        }
        _ => unreachable!(),
    }
    prompt(tr("\nPress Enter for library", "\n按回车返回游戏库"))?;
    Ok(())
}

fn wine_label(id: &std::ffi::OsStr) -> String {
    play::wine(id)
        .map(|p| p.to_string_lossy().escape_debug().to_string())
        .unwrap_or_else(|e| e.to_string())
}

fn set_wine(id: &std::ffi::OsStr) -> io::Result<bool> {
    let page = screen(&format!("Wine  /  {}", id.to_string_lossy()));
    println!("{}", fmt_ui!("Current  {}", "当前  {}", wine_label(id)));
    page.section(tr("Change version", "更改版本"));
    println!(
        "{}",
        tr(
            "Absolute path, or --reset for default.",
            "使用绝对路径，--reset 恢复默认。"
        )
    );
    let value = prompt(tr("Wine path, Enter to cancel", "Wine 路径，回车取消"))?;
    if value.is_empty() {
        return Ok(false);
    }
    play::set_wine(id, value.as_ref())?;
    Ok(true)
}

fn session(mode: &str, args: Vec<std::ffi::OsString>) -> io::Result<()> {
    screen(match mode {
        "play" => tr("Play", "启动游戏"),
        "attach" => tr("Resume", "恢复会话"),
        "headless" => tr("Headless app", "无头运行程序"),
        _ => tr("Terminal app", "终端运行程序"),
    });
    if headless::run(mode, args) != ExitCode::SUCCESS {
        prompt(tr(
            "Action failed. Press Enter to go back",
            "操作未正常完成，按回车返回",
        ))?;
    } else if mode == "headless" {
        prompt(tr(
            "Finished. Press Enter to go back",
            "程序已结束，按回车返回",
        ))?;
    }
    Ok(())
}

struct Session {
    message: String,
    details: String,
    active: Option<(String, String)>,
}

fn status() -> io::Result<Session> {
    let query = || {
        headless::status_command()
            .args(["-p", "InvocationID"])
            .output()
    };
    // After Wine exits, systemd may still be releasing the one active service slot.
    let mut result = query()?;
    for _ in 0..20 {
        if !result
            .stdout
            .split(|b| *b == b'\n')
            .any(|line| line == b"ActiveState=deactivating")
        {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
        result = query()?;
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
        "inactive" => tr("No game running", "没有运行中的游戏").into(),
        "active" => fmt_ui!("Running  {}", "运行中  {}", field("StatusText=")),
        state => fmt_ui!("Session status  {state}", "会话状态  {state}"),
    };
    let active = (field("ActiveState=") == "active").then(|| {
        (
            field("StatusText=").to_owned(),
            field("InvocationID=").to_owned(),
        )
    });
    Ok(Session {
        message,
        details: text.trim_end().to_owned(),
        active,
    })
}

pub fn stop(confirmed: bool) -> io::Result<String> {
    let current = status()?;
    let Some((id, instance)) = &current.active else {
        return if current.details.lines().any(|l| l == "ActiveState=inactive") {
            Ok(current.message)
        } else {
            Err(io::Error::other(tr(
                "Session not ready. Check status.",
                "会话状态变化中，请重新检查。",
            )))
        };
    };
    if instance.is_empty() || !play::valid_id(id.as_ref()) {
        return Err(io::Error::other(tr(
            "Cannot identify the session",
            "无法识别会话",
        )));
    }
    if !confirmed {
        println!(
            "{}",
            fmt_ui!(
                "End {id}? Unsaved progress may be lost.",
                "结束 {id}？未保存的进度可能丢失。"
            )
        );
        if !prompt(tr("End game [y/N]", "结束游戏 [y/N]"))?.eq_ignore_ascii_case("y") {
            return Ok(tr("Cancelled", "已取消").into());
        }
        if status()?.active != current.active {
            return Err(io::Error::other(tr(
                "Session changed. Stop cancelled.",
                "会话已变化，取消结束。",
            )));
        }
    }
    if !std::process::Command::new("systemctl")
        .args(["--user", "stop", "loli-game.service"])
        .status()?
        .success()
        || !status()?
            .details
            .lines()
            .any(|line| line == "ActiveState=inactive")
    {
        return Err(io::Error::other(tr(
            "Could not confirm game stopped. Check status.",
            "无法确认游戏已停止，请检查会话。",
        )));
    }
    Ok(fmt_ui!("Game stopped: {id}", "游戏已结束：{id}"))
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
        let ui = screen(tr("Library", "游戏库"));
        let current = status();
        let running = match &current {
            Ok(state) => {
                println!("{}", state.message);
                state.active.as_ref().map(|(id, _)| id.as_str())
            }
            Err(e) => {
                println!(
                    "{} {e}",
                    style(tr("Cannot read session", "无法读取会话"), "33")
                );
                None
            }
        };
        if running.is_some() {
            ui.grid(&[
                ("R", tr("Resume", "继续游戏")),
                ("S", tr("End game", "结束游戏")),
                ("M", tr("Connect player", "连接播放器")),
            ]);
            println!(
                "{}",
                tr(
                    "Ctrl+] then q keeps the game running.",
                    "Ctrl+] 再按 q 只断开，游戏继续运行。"
                )
            );
        }
        ui.section(&fmt_ui!(
            "Games  {}    Page {}/{}",
            "游戏  {} 款    页 {}/{}",
            ids.len(),
            page + 1,
            pages
        ));
        if ids.is_empty() {
            println!(
                "{}",
                fmt_ui!(
                    "Empty library. Press {} to add a game.",
                    "游戏库为空，按 {} 添加第一款游戏。",
                    key("A")
                )
            );
        }
        for (i, id) in visible.iter().enumerate() {
            let summary = if running == Some(id.as_str()) {
                style(tr("Running", "运行中"), "32")
            } else {
                match load(&config_path(root, id)) {
                    Ok(Some(game)) => format!(
                        "{:<9}  {}",
                        game.size,
                        if game.audio {
                            tr("Sound", "有声")
                        } else {
                            tr("Muted", "静音")
                        }
                    ),
                    Ok(None) => style(tr("Select EXE", "待选启动程序"), "33"),
                    Err(_) => style(tr("Invalid config", "配置异常"), "33"),
                }
            };
            ui.game(i + 1, id, &summary);
        }
        if pages > 1 {
            ui.grid(&[
                ("N", tr("Next page", "下一页")),
                ("P", tr("Previous page", "上一页")),
            ]);
        }
        ui.section(tr("Menu", "菜单"));
        ui.grid(&[
            ("A", tr("Add game", "添加游戏")),
            ("T", tr("Tools and help", "工具与帮助")),
            ("Z", "EN/ZH"),
            ("Enter", tr("Refresh", "刷新")),
            ("Q", tr("Exit menu", "退出菜单")),
        ]);
        if !notice.is_empty() {
            println!("{}", style(&notice, "1;33"));
        }
        let choice = prompt(tr("Select a game or action", "选择游戏或操作"))?;
        notice.clear();
        let result = match choice.to_ascii_lowercase().as_str() {
            "q" => return Ok(()),
            "z" => {
                crate::ui::set_chinese(!crate::ui::chinese());
                continue;
            }
            "r" => session("attach", vec![]),
            "s" => stop(false).map(|text| notice = text),
            "t" => tools(root),
            "v" => play::manage(root, None, None, ""),
            key @ ("c" | "f") => {
                ui.section(if key == "c" {
                    tr("Compatibility", "兼容性管理")
                } else {
                    tr("Video and FPS", "视频与帧率")
                });
                let input = prompt(tr(
                    "Game number on this page, Enter to cancel",
                    "本页游戏编号，回车取消",
                ))?;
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
                let page = screen(tr("Connect player", "连接播放器"));
                match crate::audio::connect_player() {
                    Ok(()) => println!(
                        "{}",
                        style(
                            tr(
                                "Player notified. Close it to disconnect.",
                                "已通知播放器开始收听，关闭播放器即可断开。"
                            ),
                            "32"
                        )
                    ),
                    Err(e) => {
                        println!("{}", style(e, "33"));
                        page.section(tr("SSH audio stream", "独立 SSH 音频通道"));
                        println!(
                            "{}",
                            tr(
                                "Open another terminal on your device.\nReplace player@server with your SSH login.",
                                "在游玩设备另开终端。\n将 player@server 换成 SSH 登录地址。"
                            )
                        );
                        println!(
                            "ssh -T player@server loli menu | ffplay -nodisp -autoexit -f ogg pipe:0"
                        );
                        println!(
                            "{}",
                            fmt_ui!(
                                "\nWhen the player is waiting, select {} in the library.",
                                "\n播放器等待连接后，在游戏库选择 {}。",
                                key("M")
                            )
                        );
                    }
                }
                prompt(tr("Press Enter for library", "按回车返回游戏库"))?;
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
                screen(tr("Add game", "添加游戏")).section(tr("Register game", "登记游戏"));
                game_id().and_then(|id| match id {
                    None => Ok(()),
                    Some(id) if ids.contains(&id) => Err(io::Error::other(tr(
                        "ID already exists. Select it from the list.",
                        "该 ID 已存在，请从列表中选择",
                    ))),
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
                    io::Error::other(fmt_ui!(
                        "SSH audio stream: {e}. Use ssh -t for the interactive menu",
                        "SSH 播放通道：{e}。打开交互菜单请使用 ssh -t"
                    ))
                })?;
            return Ok(());
        }
        return Err(io::Error::other(tr(
            "Menu requires a terminal. For SSH, use ssh -t",
            "菜单需要交互终端，SSH 连接请加 -t",
        )));
    }
    crate::ui::set_chinese(crate::terminal::detect_chinese()?);
    match library(&root) {
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => Ok(()),
        result => result,
    }
}
