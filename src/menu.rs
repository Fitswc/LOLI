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
        Ok(meta) if !meta.is_file() => return Err(io::Error::other("游戏配置必须是普通文件")),
        result => result?,
    };
    let game: Game = toml::from_str(&fs::read_to_string(path)?)
        .map_err(|e| io::Error::other(format!("{} 配置无效：{e}", path.display())))?;
    if !game.exe.is_absolute() || !headless::SIZES.contains(&game.size.as_str()) {
        return Err(io::Error::other(format!(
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
        return Err(io::Error::other("另一终端已修改该游戏，请重新选择"));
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
    print!("{label} › ");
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
        .ok_or_else(|| io::Error::other("请输入列表中的编号"))
}

fn choose_exe(root: &Path, id: &str, current: Option<&Path>) -> io::Result<Option<PathBuf>> {
    let page = screen(&format!("启动程序  /  {id}"));
    if let Some(path) = current {
        println!("当前  {path:?}");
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
                return Err(io::Error::other(format!("绑定目录 {dir:?} 没有 EXE")));
            }
            println!("绑定目录  {dir:?}");
            page.section("可选程序");
            for (i, file) in files.iter().enumerate() {
                println!("{} {:?}", key(i + 1), file.file_name().unwrap());
            }
            let choice = prompt("选择可信的启动程序，回车取消")?;
            if choice.is_empty() {
                return Ok(None);
            }
            files[number(&files, &choice)?].clone()
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            page.section("文件位置");
            println!("请输入服务器上的路径，无需引号。");
            let exe = prompt("EXE 路径，回车取消")?;
            if exe.is_empty() {
                return Ok(None);
            }
            PathBuf::from(exe)
        }
        Err(e) => return Err(e),
    };
    let exe = play::executable(path.as_os_str())?;
    if link.is_symlink() && exe.parent() != Some(fs::read_link(link)?.as_path()) {
        return Err(io::Error::other("启动程序不在此 ID 绑定的目录中"));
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
        let page = screen(&format!("游戏设置  /  {id}"));
        let cwd = play::game_cwd(id.as_ref())?;
        let wine = wine_label(id.as_ref());
        let region = game
            .compat
            .locale()
            .map(|locale| format!("{locale} / {}", game.compat.codepage))
            .unwrap_or_else(|| "继承启动环境".into());
        let args = if game.args.is_empty() {
            "无".into()
        } else {
            format!("{:?}", game.args)
        };
        page.section("启动与显示");
        page.field(
            1,
            "启动程序",
            &game
                .exe
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .escape_debug()
                .to_string(),
        );
        page.field(2, "分辨率", &game.size);
        page.field(
            3,
            "声音",
            if game.audio {
                "开启 / SSH 音频流"
            } else {
                "静音"
            },
        );
        page.field(4, "Wine", &wine);
        page.field(5, "工作目录", if cwd { r"C:\Game" } else { "默认" });
        page.section("兼容设置");
        page.field(6, "区域代码页", &region);
        page.field(7, "字体映射", &game.compat.fonts);
        page.field(8, "DLL 顺序", &game.compat.dlls);
        page.field(9, "运行库依赖", &game.compat.requires);
        page.field(10, "启动参数", &args);
        page.field(11, "兼容性管理", "运行时、依赖与图形");
        page.section("试配与诊断");
        page.grid(&[
            ("C", "自动寻找配置"),
            ("Y", "应用推荐"),
            ("H", "人工验收"),
            ("L", "诊断记录"),
            ("F", "视频与帧率"),
            ("0", "恢复默认配置"),
        ]);
        println!("\n{} 启动游戏    {} 返回游戏库", key("P"), key("B"));
        println!("设置即时保存，下次启动生效。");
        let mut next = game.clone();
        match prompt("输入编号修改，或输入操作")?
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
                game = load(&path)?.ok_or_else(|| io::Error::other("游戏配置已移除"))?;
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
                        "区域与代码页",
                        &region,
                        "936 简中   932 日文   950 繁中\n949 韩文   1252 西文",
                    ),
                    "7" => (
                        "字体映射",
                        &game.compat.fonts,
                        "缺失字体=已安装字体的英文族名\nSimSun=Noto Serif CJK SC",
                    ),
                    "8" => (
                        "DLL 顺序",
                        &game.compat.dlls,
                        "n 原生   b 内置\nd3d9=n,b;dinput8=b",
                    ),
                    _ => (
                        "运行库依赖",
                        &game.compat.requires,
                        "game:plugin/a.dll\nprefix:windows/system32/b.dll\nserver:/opt/lib/a.so",
                    ),
                };
                let page = screen(&format!("{title}  /  {id}"));
                println!(
                    "当前  {}",
                    if current.is_empty() {
                        "未设置"
                    } else {
                        current
                    }
                );
                page.section("输入格式");
                println!("{hint}");
                if key != "6" {
                    println!("多项用英文分号分隔。");
                }
                println!("\n--reset 清除此项，回车取消。");
                let value = prompt("新设置")?;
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
                                .map_err(|_| io::Error::other("请输入代码页编号"))?
                        }
                    }
                    "7" => next.compat.fonts = value,
                    "8" => next.compat.dlls = value,
                    _ => next.compat.requires = value,
                }
                next.compat.validate()?;
            }
            _ => return Err(io::Error::other("操作无效")),
        }
        if game != next {
            save(&path, Some(&game), &next)?;
            game = next;
        }
    }
}

fn resolution(current: Option<&str>) -> io::Result<Option<String>> {
    let page = screen("分辨率");
    page.section("显示尺寸");
    for (i, size) in headless::SIZES.iter().enumerate() {
        let mark = if Some(*size) == current {
            "  当前"
        } else {
            ""
        };
        println!("{} {size}{mark}", key(i + 1));
    }
    let choice = prompt("分辨率编号，回车取消")?;
    if choice.is_empty() {
        return Ok(None);
    }
    Ok(Some(
        headless::SIZES[number(&headless::SIZES, &choice)?].into(),
    ))
}

fn arguments(current: &[String]) -> io::Result<Vec<String>> {
    let page = screen("启动参数");
    if !current.is_empty() {
        page.section("当前参数");
        for arg in current {
            println!("{arg:?}");
        }
    }
    page.section("输入参数");
    println!("每行一个，保留空格，无需引号。\n空行结束，直接回车表示不带参数。");
    let mut args = Vec::new();
    loop {
        let arg = read_line("参数")?;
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
        return Err(io::Error::other("声音开关请使用游戏设置 3"));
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
    println!("使用字母、数字、下划线或连字符。");
    let id = prompt("游戏 ID，回车取消")?;
    if id.is_empty() {
        return Ok(None);
    }
    if !play::valid_id(id.as_ref()) {
        return Err(io::Error::other(
            "ID 仅限字母、数字、下划线和连字符，不能以连字符开头",
        ));
    }
    Ok(Some(id))
}

fn temporary(mode: &str) -> io::Result<()> {
    let id = if mode == "play" {
        let Some(id) = game_id()? else {
            return Ok(());
        };
        println!("沿用该 ID 的 Prefix、Wine 和兼容设置，不改写游戏库启动配置。");
        Some(id)
    } else {
        println!("此程序仅在本次会话运行。请使用可信的服务端程序。");
        None
    };
    let exe = prompt(if id.is_some() {
        "服务器 EXE 路径，回车取消"
    } else {
        "Linux 程序名或路径，回车取消"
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
        let page = screen("声音");
        page.section("音频模式");
        page.grid(&[("1", "静音"), ("2", "独立音频流")]);
        match prompt("选择模式，回车取消")?.as_str() {
            "1" => false,
            "2" => true,
            "" => return Ok(()),
            _ => return Err(io::Error::other("请输入 1 或 2")),
        }
    } else {
        false
    };
    launch(mode, id.as_deref(), exe.into(), size, args, audio)
}

fn tools(root: &Path) -> io::Result<()> {
    let page = screen("工具与帮助");
    let checks = [
        ("1", "环境检查"),
        ("2", "含音频检查"),
        ("8", "会话详细状态"),
    ];
    let launchers = [
        ("3", "终端运行程序"),
        ("4", "无头运行程序"),
        ("5", "临时启动游戏"),
    ];
    let settings = [
        ("6", "Wine 与目录"),
        ("7", "全部游戏 ID"),
        ("9", "帮助与版本"),
    ];
    page.section("诊断");
    page.grid(&checks);
    page.section("临时运行");
    page.grid(&launchers);
    page.section("管理与帮助");
    page.grid(&settings);
    println!("\n{} 返回游戏库", key("B"));
    let choice = prompt("选择工具")?;
    if matches!(choice.as_str(), "b" | "B" | "") {
        return Ok(());
    }
    let (_, title) = checks
        .into_iter()
        .chain(launchers)
        .chain(settings)
        .find(|(k, _)| *k == choice)
        .ok_or_else(|| io::Error::other("操作无效"))?;
    let page = screen(title);
    match choice.as_str() {
        "1" | "2" => {
            page.section("服务器组件");
            let result = crate::doctor::check(choice == "2", |name, path| {
                if let Some(file) = path {
                    println!("{} {name:<15} {}", style("[可用]", "32"), file.display());
                } else {
                    println!("{} {name}", style("[缺失]", "1;33"));
                }
            });
            if result != ExitCode::SUCCESS {
                println!("\n{} 在运行时管理中安装缺失组件。", key("V"));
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
            println!("工作目录  {}", if cwd { r"C:\Game" } else { "默认" });
            page.section("更改设置");
            page.grid(&[("4", "设置 Wine"), ("5", "切换工作目录")]);
            match prompt("选择操作，回车返回")?.as_str() {
                "4" => {
                    if !set_wine(id.as_ref())? {
                        return Ok(());
                    }
                }
                "5" => play::set_game_cwd(id.as_ref(), !cwd)?,
                "" => return Ok(()),
                _ => return Err(io::Error::other("操作无效")),
            }
            println!("{}", style("设置已保存。", "32"));
        }
        "7" => {
            let ids = games(root)?;
            page.section(&format!("共 {} 款", ids.len()));
            for id in ids {
                println!("{id}");
            }
        }
        "8" => {
            page.section("当前会话");
            println!("{}", status(true)?);
        }
        "9" => {
            println!(
                "LOLI Offers Literature Anywhere  v{}",
                env!("CARGO_PKG_VERSION")
            );
            page.section("游戏库");
            page.grid(&[
                ("A", "添加游戏"),
                ("R", "恢复会话"),
                ("M", "连接播放器"),
                ("V", "管理运行时"),
                ("C", "兼容性管理"),
                ("F", "视频与帧率"),
            ]);
            page.section("游戏设置");
            page.grid(&[
                ("11", "兼容性管理"),
                ("C", "自动寻找配置"),
                ("L", "诊断记录"),
                ("Y", "应用推荐"),
                ("H", "人工验收"),
                ("0", "恢复默认配置"),
            ]);
            page.section("游玩与音频");
            println!("先按 Ctrl+] 再按 q，断开并保留会话。\n有声模式需要独立 SSH 通道和播放器。");
            if !prompt("\n[D] 命令参考，回车返回游戏库")?.eq_ignore_ascii_case("d") {
                return Ok(());
            }
            screen("命令参考");
            println!("{}", crate::HELP);
        }
        _ => unreachable!(),
    }
    prompt("\n按回车返回游戏库")?;
    Ok(())
}

fn wine_label(id: &std::ffi::OsStr) -> String {
    play::wine(id)
        .map(|p| p.to_string_lossy().escape_debug().to_string())
        .unwrap_or_else(|e| e.to_string())
}

fn set_wine(id: &std::ffi::OsStr) -> io::Result<bool> {
    let page = screen(&format!("Wine  /  {}", id.to_string_lossy()));
    println!("当前  {}", wine_label(id));
    page.section("更改版本");
    println!("使用绝对路径，--reset 恢复默认。");
    let value = prompt("Wine 路径，回车取消")?;
    if value.is_empty() {
        return Ok(false);
    }
    play::set_wine(id, value.as_ref())?;
    Ok(true)
}

fn session(mode: &str, args: Vec<std::ffi::OsString>) -> io::Result<()> {
    screen(match mode {
        "play" => "启动游戏",
        "attach" => "恢复会话",
        "headless" => "无头运行程序",
        _ => "终端运行程序",
    });
    if headless::run(mode, args) != ExitCode::SUCCESS {
        prompt("操作未正常完成，按回车返回")?;
    } else if mode == "headless" {
        prompt("程序已结束，按回车返回")?;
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
        "inactive" => "没有运行中的游戏".into(),
        "active" => format!("运行中  {}", field("StatusText=")),
        state => format!("会话状态  {state}"),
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
        let ui = screen("游戏库");
        match status(false) {
            Ok(state) => println!("会话  {state}"),
            Err(e) => println!("{} {e}", style("无法读取会话", "33")),
        }
        ui.section(&format!(
            "游戏  {} 款    页 {}/{}",
            ids.len(),
            page + 1,
            pages
        ));
        if ids.is_empty() {
            println!("游戏库为空，按 {} 添加第一款游戏。", key("A"));
        }
        for (i, id) in visible.iter().enumerate() {
            let summary = match load(&config_path(root, id)) {
                Ok(Some(game)) => format!(
                    "{:<9}  {}",
                    game.size,
                    if game.audio { "有声" } else { "静音" }
                ),
                Ok(None) => style("待选启动程序", "33"),
                Err(_) => style("配置异常", "33"),
            };
            ui.game(i + 1, id, &summary);
        }
        if pages > 1 {
            ui.grid(&[("N", "下一页"), ("P", "上一页")]);
        }
        ui.section("游戏与会话");
        ui.grid(&[
            ("A", "添加游戏"),
            ("R", "恢复会话"),
            ("M", "连接播放器"),
            ("V", "运行时与依赖"),
            ("C", "兼容性管理"),
            ("F", "视频与帧率"),
        ]);
        ui.section("菜单");
        ui.grid(&[("T", "工具与帮助"), ("回车", "刷新"), ("Q", "退出菜单")]);
        println!("游戏中按 Ctrl+] 再按 q，保留会话。");
        if !notice.is_empty() {
            println!("{}", style(&notice, "1;33"));
        }
        let choice = prompt("选择游戏或操作")?;
        notice.clear();
        let result = match choice.to_ascii_lowercase().as_str() {
            "q" => return Ok(()),
            "r" => session("attach", vec![]),
            "t" => tools(root),
            "v" => play::manage(root, None, None, ""),
            key @ ("c" | "f") => {
                ui.section(if key == "c" {
                    "兼容性管理"
                } else {
                    "视频与帧率"
                });
                let input = prompt("本页游戏编号，回车取消")?;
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
                let page = screen("连接播放器");
                match crate::audio::connect_player() {
                    Ok(()) => println!(
                        "{}",
                        style("已通知播放器开始收听，关闭播放器即可断开。", "32")
                    ),
                    Err(e) => {
                        println!("{}", style(e, "33"));
                        page.section("独立 SSH 音频通道");
                        println!("在游玩设备另开终端。\n将 player@server 换成 SSH 登录地址。");
                        println!(
                            "ssh -T player@server loli menu | ffplay -nodisp -autoexit -f ogg pipe:0"
                        );
                        println!("\n播放器等待连接后，在游戏库选择 {}。", key("M"));
                    }
                }
                prompt("按回车返回游戏库")?;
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
                screen("添加游戏").section("登记游戏");
                game_id().and_then(|id| match id {
                    None => Ok(()),
                    Some(id) if ids.contains(&id) => {
                        Err(io::Error::other("该 ID 已存在，请从列表中选择"))
                    }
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
                    io::Error::other(format!("SSH 播放通道：{e}。打开交互菜单请使用 ssh -t"))
                })?;
            return Ok(());
        }
        return Err(io::Error::other("菜单需要交互终端，SSH 连接请加 -t"));
    }
    match library(&root) {
        Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => Ok(()),
        result => result,
    }
}
