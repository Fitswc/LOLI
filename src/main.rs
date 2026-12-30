#[cfg(not(target_os = "linux"))]
compile_error!("LOLI requires a Linux Server target. Build for Linux.");

#[cfg(target_os = "linux")]
mod audio;
#[cfg(target_os = "linux")]
mod compat;
#[cfg(target_os = "linux")]
mod doctor;
#[cfg(target_os = "linux")]
mod headless;
#[cfg(target_os = "linux")]
mod menu;
#[cfg(target_os = "linux")]
mod play;
#[cfg(target_os = "linux")]
mod terminal;
#[cfg(target_os = "linux")]
mod ui;

use std::{env, process::ExitCode};

const HELP: &str = "LOLI (LOLI Offers Literature Anywhere)

Usage: loli <command>

  -V, --version  Show version
  -h, --help     Show help

Linux Server
  menu           Open library and settings. T for tools, M to connect audio
  list           List registered games and existing Wine prefixes
  headless [--size 960x540|1280x720|1920x1080] -- program [args...]
                 Run a GUI program on a private display (default 1280x720)
  terminal [--size WxH] -- program [args...]
                 Display via Kitty Graphics or Sixel. Press Ctrl+] then q to exit
  play ID [--size WxH] -- game.exe [args...] [-audio_on|-audio_off]
                 Start with saved settings and attach. Ctrl+] then q to detach
                 Muted by default. -audio_on requires a separate player
  audio          Stream Ogg Opus over a separate ssh -T connection
  attach         Resume video and input for the running game
  status         Show background session status
  stop [--yes]   End this user's game. Unsaved progress may be lost
  prefix list    List Wine and Proton environments with disk usage
  prefix delete ID [--wine|--proton] [--dry-run]
                 Preview or type ID to delete. Saves inside will be lost
                 Library: S stop, T then E environments. Game: X advanced, E environment
  wine ID [absolute-path-to-wine | --reset]
                 View or set Wine. --reset uses the global default or PATH
                 Library: V runtimes, C compatibility, F video and SSH frame rate
                 Settings: 11 repair/graphics, C auto-detect, L reports, Y apply
  cwd ID [game | --reset]
                 View working directory mode. game uses C:\\Game, --reset uses Wine
  doctor [--audio] Check server dependencies and optionally audio support";

#[cfg(target_os = "linux")]
fn menu_help() -> &'static str {
    ui::tr(
        HELP,
        "LOLI (LOLI Offers Literature Anywhere)

用法  loli <命令>

  -V, --version  显示版本
  -h, --help     显示帮助

Linux 服务端
  menu           打开游戏库、会话和设置，T 进入工具，M 连接独立 SSH 播放通道
  list           列出已登记的游戏和已有 Wine Prefix
  headless [--size 960x540|1280x720|1920x1080] -- 程序 [参数...]
                 在私有虚拟显示器中运行图形程序（默认 1280x720）
  terminal [--size 同上] -- 程序 [参数...]
                 自动使用 Kitty Graphics 或 Sixel 显示窗口，按 Ctrl+] 再按 q 退出
  play 游戏ID [--size 同上] -- 游戏.exe [参数...] [-audio_on|-audio_off]
                 后台启动并连接游戏，按 Ctrl+] 再按 q 断开，应用游戏菜单中的兼容设置
                 默认静音，-audio_on 启用独立音频流，需另接播放器
  audio          输出当前有声游戏的 Ogg Opus 流，使用独立的 ssh -T 通道
  attach         重新连接当前游戏的画面和输入
  status         查询后台游戏状态
  stop [--yes]   结束当前用户的游戏。未保存进度可能丢失
  prefix list    列出 Wine 和 Proton 环境及占用空间
  prefix delete 游戏ID [--wine|--proton] [--dry-run]
                 预览或输入 ID 确认删除，环境内存档会丢失
                 游戏库 S 结束，T 再按 E 查看环境。游戏页 X 高级设置，E 管理环境
  wine 游戏ID [Wine程序绝对路径 | --reset]
                 查询或设置该游戏的 Wine，--reset 恢复全局默认或 PATH 中的 wine
                 游戏库 V 管理版本，C 兼容性管理，F 视频解码、转码和 SSH 帧率
                 游戏设置 11 修复依赖并选择图形后端，C 自动试配，L 诊断，Y 应用推荐
  cwd 游戏ID [game | --reset]
                 查询工作目录模式，game 固定为 C:\\Game，--reset 恢复 Wine 默认
  doctor [--audio] 检查游戏运行所需的外部程序，可选检查有声模式",
    )
}

fn main() -> ExitCode {
    let mut args = env::args_os().skip(1);
    let command = args.next().unwrap_or_else(|| {
        #[cfg(target_os = "linux")]
        if menu::interactive() {
            return "menu".into();
        }
        "--help".into()
    });
    #[cfg(target_os = "linux")]
    if let Some(mode @ ("headless" | "terminal" | "play" | "attach" | "status" | "audio")) =
        command.to_str()
    {
        return headless::run(mode, args.collect());
    }
    #[cfg(target_os = "linux")]
    if command == "stop" || command == "prefix" {
        let args: Vec<_> = args.collect();
        let result = match args.as_slice() {
            [] if command == "stop" => menu::stop(false).map(|text| println!("{text}")),
            [yes] if command == "stop" && yes == "--yes" => {
                menu::stop(true).map(|text| println!("{text}"))
            }
            [list] if command == "prefix" && list == "list" => play::prefix(&args),
            [delete, id, flags @ ..]
                if command == "prefix"
                    && delete == "delete"
                    && play::valid_id(id)
                    && flags
                        .iter()
                        .all(|f| f == "--wine" || f == "--proton" || f == "--dry-run")
                    && flags.iter().filter(|f| *f == "--dry-run").count() <= 1
                    && flags.iter().filter(|f| *f != "--dry-run").count() <= 1 =>
            {
                play::prefix(&args)
            }
            _ => {
                eprintln!("{HELP}");
                return ExitCode::from(2);
            }
        };
        return match result {
            Ok(()) => ExitCode::SUCCESS,
            Err(e) => {
                eprintln!("loli  {e}");
                ExitCode::FAILURE
            }
        };
    }
    match (command.to_str(), args.next()) {
        #[cfg(target_os = "linux")]
        (Some(mode @ ("menu" | "list")), None) => {
            if let Err(error) = menu::run(mode) {
                eprintln!("loli  {error}");
                return ExitCode::FAILURE;
            }
        }
        #[cfg(target_os = "linux")]
        (Some(mode @ ("wine" | "cwd")), Some(id)) if play::valid_id(&id) && args.len() <= 1 => {
            let result = match (mode, args.next()) {
                ("wine", Some(value)) => play::set_wine(&id, &value),
                ("wine", None) => play::wine(&id).map(|path| println!("{}", path.display())),
                (_, None) => play::game_cwd(&id)
                    .map(|on| println!("{}", if on { r"C:\Game" } else { "default" })),
                (_, Some(value)) if value == "game" => play::set_game_cwd(&id, true),
                (_, Some(value)) if value == "--reset" => play::set_game_cwd(&id, false),
                _ => {
                    eprintln!("{HELP}");
                    return ExitCode::from(2);
                }
            };
            if let Err(error) = result {
                eprintln!("loli  {error}");
                return ExitCode::FAILURE;
            }
        }
        #[cfg(target_os = "linux")]
        (Some("doctor"), None) => return doctor::run(false),
        #[cfg(target_os = "linux")]
        (Some("doctor"), Some(flag)) if flag == "--audio" && args.len() == 0 => {
            return doctor::run(true);
        }
        (Some("-V" | "--version"), None) => println!("loli {}", env!("CARGO_PKG_VERSION")),
        (Some("-h" | "--help"), None) => println!("{HELP}"),
        _ => {
            eprintln!("Invalid command or arguments.\n{HELP}");
            return ExitCode::from(2);
        }
    }
    ExitCode::SUCCESS
}
