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
  wine ID [absolute-path-to-wine | --reset]
                 View or set Wine. --reset uses the global default or PATH
                 Library: V runtimes, C compatibility, F video and SSH frame rate
                 Settings: 11 repair/graphics, C auto-detect, L reports, Y apply
  cwd ID [game | --reset]
                 View working directory mode. game uses C:\\Game, --reset uses Wine
  doctor [--audio] Check server dependencies and optionally audio support";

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
