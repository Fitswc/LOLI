use std::{
    env,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::ExitCode,
};

pub fn is_executable(file: &Path) -> bool {
    file.metadata()
        .is_ok_and(|meta| meta.is_file() && meta.permissions().mode() & 0o111 != 0)
}

pub fn find(name: &str) -> Option<PathBuf> {
    env::split_paths(&env::var_os("PATH")?)
        .map(|dir| dir.join(name))
        .find(|file| is_executable(file))
}

pub fn run(audio: bool) -> ExitCode {
    check(audio, |name, file| match file {
        Some(file) => println!("[OK] {name}  {}", file.display()),
        None => println!("[MISSING] {name}"),
    })
}

pub fn check(audio: bool, mut report: impl FnMut(&str, Option<&Path>)) -> ExitCode {
    let mut status = ExitCode::SUCCESS;
    for name in [
        "systemd-run",
        "systemctl",
        "sway",
        "Xwayland",
        "wayvnc",
        "farsee",
        "wine",
    ]
    .into_iter()
    .chain(crate::audio::TOOLS.iter().copied().filter(|_| audio))
    {
        let resolved = if name == "wine" {
            match crate::play::default_wine() {
                Ok(Some(path)) => is_executable(&path).then_some(path),
                Ok(None) => find(name),
                Err(_) => None,
            }
        } else {
            find(name)
        };
        report(name, resolved.as_deref());
        if resolved.is_none() {
            status = ExitCode::FAILURE;
        }
    }
    status
}
