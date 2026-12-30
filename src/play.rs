use crate::ui::{fmt_ui, tr};
use std::{
    env,
    ffi::{OsStr, OsString},
    fs, io,
    os::unix::fs::{DirBuilderExt, symlink},
    path::{Path, PathBuf},
    process::Command,
};

pub fn valid_id(id: &OsStr) -> bool {
    id.to_str().is_some_and(|s| {
        !s.is_empty()
            && !s.starts_with('-')
            && s.chars()
                .all(|c| c.is_alphanumeric() || matches!(c, '-' | '_'))
    })
}

pub(crate) fn data_home() -> io::Result<PathBuf> {
    let root = env::var_os("XDG_DATA_HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .or_else(|| env::home_dir().map(|p| p.join(".local/share")))
        .ok_or_else(|| {
            io::Error::other(tr(
                "Cannot locate Wine data directory",
                "无法确定 Wine 数据目录",
            ))
        })?;
    let current = root.join("loli");
    let legacy = root.join("gge");
    // Keep existing prefixes and their Wine selection together after the rename.
    if !current.try_exists()? && legacy.try_exists()? {
        return Ok(legacy);
    }
    Ok(current)
}

fn wine_link(id: &OsStr) -> io::Result<PathBuf> {
    Ok(data_home()?.join("wine").join(id))
}

fn check_wine(path: &Path) -> io::Result<()> {
    if !path.is_absolute() || !crate::doctor::is_executable(path) {
        return Err(io::Error::other(fmt_ui!(
            "Use an absolute path to a Wine executable: {}",
            "请指定可执行的 Wine 程序绝对路径，{}",
            path.display()
        )));
    }
    Ok(())
}

fn configured_wine(link: &Path) -> io::Result<Option<PathBuf>> {
    match fs::read_link(link) {
        Ok(path) => Ok(Some(path)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(io::Error::other(fmt_ui!(
            "Cannot read {}: {e}",
            "无法读取 {}，{e}",
            link.display()
        ))),
    }
}

pub fn default_wine() -> io::Result<Option<PathBuf>> {
    configured_wine(&data_home()?.join("wine-default"))
}

pub fn wine(id: &OsStr) -> io::Result<PathBuf> {
    let path = match configured_wine(&wine_link(id)?)? {
        Some(path) => Some(path),
        None => default_wine()?,
    };
    let Some(path) = path else {
        return Ok("wine".into());
    };
    check_wine(&path)?;
    Ok(path)
}

fn runtime_lock(root: &Path, shared: bool) -> io::Result<fs::File> {
    let dir = root.join("runtimes");
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&dir)?;
    let file = fs::File::open(dir)?;
    if shared {
        file.try_lock_shared()
    } else {
        file.try_lock()
    }
    .map_err(|e| {
        io::Error::other(fmt_ui!(
            "Game or runtime manager is busy: {e}",
            "游戏或运行时管理正在使用，{e}"
        ))
    })?;
    Ok(file)
}

fn manager(root: &Path, page: &str) -> io::Result<Command> {
    let mut cmd = Command::new("python3");
    cmd.env("LOLI_BIN", env::current_exe()?)
        .env("LOLI_UI_LANG", tr("en", "zh"))
        .env("LOLI_PAGE", page);
    cmd.args(["-I", "-B", "-u", "-c", include_str!("../scripts/manage.py")])
        .arg(root);
    Ok(cmd)
}

pub fn prefix(args: &[OsString]) -> io::Result<()> {
    let status = manager(&data_home()?, "prefix")?
        .arg("--prefix")
        .args(args)
        .status()?;
    if !status.success() {
        return Err(io::Error::other("Prefix operation failed"));
    }
    Ok(())
}

pub fn manage(root: &Path, id: Option<&str>, exe: Option<&Path>, page: &str) -> io::Result<()> {
    let mut cmd = manager(root, page)?;
    if let Some(id) = id {
        cmd.arg(id);
    }
    if let Some(exe) = exe {
        cmd.arg(exe);
    }
    if !cmd.status()?.success() {
        return Err(io::Error::other(tr(
            "Compatibility manager failed. Check the output above and Python 3.11+",
            "兼容性管理失败，请检查上方提示及 Python 3.11+",
        )));
    }
    Ok(())
}

pub fn set_wine(id: &OsStr, value: &OsStr) -> io::Result<()> {
    let root = data_home()?;
    let _lock = runtime_lock(&root, false)?;
    if root
        .join("graphics")
        .join(id)
        .with_extension("toml")
        .try_exists()?
    {
        return Err(io::Error::other(tr(
            "Reset the graphics backend in game setting 11 first",
            "请先在游戏设置 11 重置图形后端",
        )));
    }
    let link = wine_link(id)?;
    // Only replace our links, including ones whose Wine installation was removed.
    let existing = configured_wine(&link)?;
    if value == "--reset" {
        if existing.is_some() {
            fs::remove_file(link)?;
        }
        return Ok(());
    }
    let path = Path::new(value);
    check_wine(path)?;
    fs::create_dir_all(link.parent().unwrap())?;
    // A launch concurrent with an update must never see a gap and use system Wine.
    let temp = link.with_extension(format!("tmp-{}", std::process::id()));
    symlink(path, &temp)?;
    if let Err(e) = fs::rename(&temp, &link) {
        let _ = fs::remove_file(temp);
        return Err(e);
    }
    Ok(())
}

pub fn game_cwd(id: &OsStr) -> io::Result<bool> {
    let marker = data_home()?.join("game-cwd").join(id);
    match fs::symlink_metadata(&marker) {
        Ok(meta) if meta.is_dir() => Ok(true),
        Ok(_) => Err(io::Error::other(fmt_ui!(
            "Invalid working directory setting: {}",
            "工作目录设置异常，{}",
            marker.display()
        ))),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e),
    }
}

pub fn set_game_cwd(id: &OsStr, enabled: bool) -> io::Result<()> {
    let _lock = runtime_lock(&data_home()?, false)?;
    let marker = data_home()?.join("game-cwd").join(id);
    if game_cwd(id)? == enabled {
        return Ok(());
    }
    if enabled {
        fs::create_dir_all(marker)
    } else {
        fs::remove_dir(marker)
    }
}

pub fn executable(exe: &OsStr) -> io::Result<PathBuf> {
    let path = Path::new(exe);
    if !path.is_file()
        || !path
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("exe"))
    {
        return Err(io::Error::other(fmt_ui!(
            "Specify a valid game .exe file: {}",
            "请指定有效的游戏 .exe 文件，{}",
            path.display()
        )));
    }
    path.canonicalize()
}

pub struct Game<'a> {
    pub id: &'a str,
    pub wine: PathBuf,
    path: PathBuf,
    prefix: PathBuf,
    compat: crate::compat::Compat,
    proton: Option<PathBuf>,
    graphics: String,
    _lock: fs::File,
}

impl<'a> Game<'a> {
    pub fn prepare(id: &'a OsStr, exe: &OsStr) -> io::Result<Self> {
        let path = executable(exe)?;
        let root = data_home()?;
        let id = id.to_str().unwrap(); // valid_id already checked
        let mut compat = crate::menu::compatibility(&root, id)?;
        if env::var_os("LOLI_HEADLESS_WORKER").is_none() && root.join("auto").join(id).is_file() {
            manage(&root, Some(id), Some(&path), "")?;
        }
        let lock = runtime_lock(&root, true)?;
        let mut wine = wine(id.as_ref())?;
        let proton = if wine.file_name() == Some(OsStr::new("proton"))
            && wine.starts_with(root.join("runtimes"))
        {
            let folder = wine.parent().unwrap().to_owned();
            wine = root.join("umu-run").canonicalize()?;
            check_wine(&wine)?;
            Some(folder)
        } else {
            None
        };
        let prefix = root
            .join(if proton.is_some() {
                "proton"
            } else {
                "prefixes"
            })
            .join(id);
        let state = root.join("graphics").join(id).with_extension("toml");
        let mut graphics = String::new();
        if state.try_exists()? {
            #[derive(serde::Deserialize)]
            struct State {
                mode: String,
                files: std::collections::BTreeMap<String, String>,
            }
            let config: State =
                toml::from_str(&fs::read_to_string(state)?).map_err(io::Error::other)?;
            graphics = config.mode;
            if !matches!(graphics.as_str(), "wined3d" | "dxvk" | "vkd3d")
                || config
                    .files
                    .keys()
                    .any(|dll| !prefix.join("drive_c/windows").join(dll).is_file())
            {
                return Err(io::Error::other(tr(
                    "Incomplete graphics installation. Reset it in game setting 11",
                    "图形安装不完整，请在游戏设置 11 重置",
                )));
            }
            if proton.is_none() {
                let order = match graphics.as_str() {
                    "dxvk" => "d3d8,d3d9,d3d10core,d3d11,dxgi=n,b",
                    "vkd3d" => "d3d8,d3d9,d3d10core,d3d11,dxgi,d3d12,d3d12core=n,b",
                    _ => "d3d8,d3d9,d3d10core,d3d11,dxgi=b",
                };
                if !compat.dlls.is_empty() {
                    compat.dlls.push(';');
                }
                compat.dlls.push_str(order);
            }
        }
        compat.check(path.parent().unwrap(), &prefix)?;
        Ok(Self {
            id,
            wine,
            path,
            prefix,
            compat,
            proton,
            graphics,
            _lock: lock,
        })
    }

    pub fn uses_vulkan(&self) -> bool {
        matches!(self.graphics.as_str(), "dxvk" | "vkd3d")
            || (self.proton.is_some() && self.graphics.is_empty())
    }

    pub fn fps(&self) -> u8 {
        self.compat.fps.unwrap_or(30)
    }

    pub fn command(&self, mut wine: Command) -> io::Result<Command> {
        let path = &self.path;
        let prefix = &self.prefix;
        // Give Wine its own home so new Documents links don't target the user's files.
        let home = prefix.join("home");
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&home)?;
        // Some KiriKiri builds fail to resolve resources via Wine's long Z: path.
        let directory = path.parent().unwrap();
        bind_directory(prefix, directory)?;
        wine.env("WINEPREFIX", prefix)
            .env("XDG_DATA_HOME", home.join(".local/share"))
            .env("HOME", home);
        if let Some(proton) = &self.proton {
            wine.env("PROTONPATH", proton)
                .env("GAMEID", "umu-default")
                .env("UMU_FOLDERS_PATH", data_home()?.join("steam-runtime"))
                .env("UMU_RUNTIME_UPDATE", "0")
                .env("PYTHONSAFEPATH", "1")
                .env(
                    "PYTHONPATH",
                    self.wine
                        .parent()
                        .unwrap()
                        .parent()
                        .unwrap()
                        .join("lib/python3/dist-packages"),
                );
            if self.graphics == "wined3d" {
                wine.env("PROTON_USE_WINED3D", "1");
            }
        }
        self.compat.apply(&mut wine, prefix)?;
        let mut program = OsString::from("C:\\Game\\");
        program.push(path.file_name().unwrap());
        // Wine can translate the same Unix directory to Z: even with a C: executable.
        if game_cwd(self.id.as_ref())? {
            if self.proton.is_some() {
                wine.arg(prefix.join("drive_c/windows/system32/start.exe"));
            } else {
                wine.arg("start");
            }
            wine.args(["/wait", "/d", r"C:\Game"]);
        } else if self.proton.is_some() {
            program = path.as_os_str().to_owned();
        }
        wine.current_dir(directory).arg(program);
        Ok(wine)
    }
}

fn bind_directory(prefix: &Path, directory: &Path) -> io::Result<()> {
    let drive = prefix.join("drive_c");
    fs::create_dir_all(&drive)?;
    let link = drive.join("Game");
    match symlink(directory, &link) {
        Ok(()) => {}
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
            if fs::read_link(&link).as_deref().ok() != Some(directory) {
                return Err(io::Error::other(fmt_ui!(
                    "{} is in use. Choose a different game ID for another folder",
                    "{} 已被占用，请为另一个游戏目录使用不同的游戏 ID",
                    link.display()
                )));
            }
        }
        Err(e) => return Err(e),
    }
    Ok(())
}

#[test]
fn changing_directory_never_redirects_an_existing_game() {
    let dir = env::temp_dir().join(format!("loli-game-test-{}", std::process::id()));
    fs::create_dir(&dir).unwrap();
    let original = dir.join("ゲーム A");
    bind_directory(&dir, &original).unwrap();
    bind_directory(&dir, &original).unwrap();
    assert!(bind_directory(&dir, &dir.join("other")).is_err());
    assert_eq!(fs::read_link(dir.join("drive_c/Game")).unwrap(), original);
    fs::remove_dir_all(dir).unwrap();
}
