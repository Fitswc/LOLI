use crate::ui::{fmt_ui, tr};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs, io,
    path::{Component, Path},
    process::{Command, Stdio},
};

#[derive(Clone, Default, PartialEq, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct Compat {
    pub codepage: u16,
    pub fonts: String,
    pub dlls: String,
    pub requires: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub video: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fps: Option<u8>,
}

fn entries(value: &str) -> impl Iterator<Item = &str> {
    value.split_terminator(';')
}

fn pairs(value: &str) -> io::Result<BTreeMap<String, String>> {
    let mut result = BTreeMap::new();
    let mut names = BTreeSet::new();
    for entry in entries(value) {
        let Some((name, target)) = entry.split_once('=') else {
            return Err(io::Error::other(tr(
                "Use name=value pairs separated by semicolons",
                "应使用 名称=值，多项用英文分号分隔",
            )));
        };
        if name.is_empty() || name.trim() != name || !names.insert(name.to_lowercase()) {
            return Err(io::Error::other(tr(
                "Invalid or duplicate name",
                "名称无效或重复",
            )));
        }
        result.insert(name.to_owned(), target.to_owned());
    }
    Ok(result)
}

impl Compat {
    pub fn is_default(&self) -> bool {
        self == &Self::default()
    }

    // Wine derives the ANSI code page from the locale. Never edit system NLS keys.
    pub fn locale(&self) -> Option<&'static str> {
        match self.codepage {
            936 => Some("zh_CN.UTF-8"),
            932 => Some("ja_JP.UTF-8"),
            950 => Some("zh_TW.UTF-8"),
            949 => Some("ko_KR.UTF-8"),
            1252 => Some("C.UTF-8"),
            _ => None,
        }
    }

    pub fn validate(&self) -> io::Result<()> {
        if !matches!(self.video.as_str(), "" | "builtin" | "software" | "native")
            || !matches!(self.fps, None | Some(10 | 15 | 24 | 30))
            || (self.codepage != 0 && self.locale().is_none())
            || [&self.fonts, &self.dlls, &self.requires]
                .iter()
                .any(|s| s.chars().any(char::is_control))
        {
            return Err(io::Error::other(tr(
                "Invalid code page or compatibility settings",
                "代码页或兼容设置无效",
            )));
        }
        for (name, target) in pairs(&self.fonts)? {
            // reg.exe writes in the active code page. Compare Latin family names losslessly.
            if name.starts_with(['/', '-'])
                || name.encode_utf16().count() > 31
                || !target.is_ascii()
                || target.trim() != target
                || target.is_empty()
                || target.starts_with(['/', '-'])
                || target.contains('=')
                || target.len() > 31
            {
                return Err(io::Error::other(tr(
                    "Font names must be at most 31 characters. Use an English target family name",
                    "字体名限 31 字符，目标请用英文族名",
                )));
            }
        }
        for (name, order) in pairs(&self.dlls)? {
            if !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
                || !matches!(order.as_str(), "n" | "b" | "n,b" | "b,n" | "")
            {
                return Err(io::Error::other(tr(
                    "DLL order must be n, b, n,b or b,n. Leave blank to disable",
                    "DLL 顺序应为 n、b、n,b、b,n 或留空禁用",
                )));
            }
        }
        for item in entries(&self.requires) {
            let Some((base @ ("game" | "prefix" | "server"), file)) = item.split_once(':') else {
                return Err(io::Error::other(tr(
                    "Use game:, prefix: or server: for dependencies",
                    "依赖请使用 game:、prefix: 或 server:",
                )));
            };
            let file = if base == "server" {
                file.strip_prefix('/').ok_or_else(|| {
                    io::Error::other(tr(
                        "Server dependencies require an absolute path",
                        "服务器依赖必须使用绝对路径",
                    ))
                })?
            } else {
                file
            };
            if file.is_empty()
                || file.contains(['\\', ':'])
                || !Path::new(file)
                    .components()
                    .all(|c| matches!(c, Component::Normal(_)))
            {
                return Err(io::Error::other(tr(
                    "Use relative file paths with / as the separator",
                    "依赖必须是相对文件路径，目录用 / 分隔",
                )));
            }
        }
        Ok(())
    }

    pub fn check(&self, directory: &Path, prefix: &Path) -> io::Result<()> {
        if let Some(locale) = self.locale() {
            let all = Command::new("locale").arg("-a").output()?;
            let name = locale.replace("UTF-8", "utf8");
            if !all.status.success()
                || !String::from_utf8_lossy(&all.stdout)
                    .lines()
                    .any(|s| s == name || s == locale)
            {
                return Err(io::Error::other(fmt_ui!(
                    "Server locale {locale} missing. Check locale -a",
                    "服务端缺少区域 {locale}，请检查 locale -a"
                )));
            }
        }
        for item in entries(&self.requires) {
            let (base, file) = item.split_once(':').unwrap();
            let path = match base {
                "game" => directory.join(file),
                "server" => file.into(),
                _ => prefix.join("drive_c").join(file),
            };
            if !path.is_file() {
                return Err(io::Error::other(fmt_ui!(
                    "Missing dependency {item}. Install it on the server first",
                    "缺少运行库依赖 {item}，请先在服务器准备文件"
                )));
            }
        }
        Ok(())
    }

    pub fn apply(&self, wine: &mut Command, prefix: &Path) -> io::Result<()> {
        if let Some(locale) = self.locale() {
            wine.env("LC_ALL", locale).env("LANG", locale);
        }
        let mut overrides = self.dlls.clone();
        if !self.video.is_empty() {
            let order = if self.video == "native" { "n,b" } else { "b" };
            if !overrides.is_empty() {
                overrides.push(';');
            }
            overrides
                .push_str("quartz,amstream,mf,mfplat,mfreadwrite,mciqtz32,mciavi32,winegstreamer=");
            overrides.push_str(order);
            if self.video == "software" {
                wine.env("GST_PLUGIN_FEATURE_RANK", "avdec_h264:512,avdec_h265:512,avdec_vc1:512,avdec_wmv3:512,avdec_vp9:512,avdec_mpeg2video:512");
            }
        }
        if !overrides.is_empty() {
            wine.env("WINEDLLOVERRIDES", overrides);
        }
        sync_fonts(wine, prefix, pairs(&self.fonts)?)
    }
}

fn sync_fonts(wine: &Command, prefix: &Path, wanted: BTreeMap<String, String>) -> io::Result<()> {
    let state = prefix.join(".loli-fonts.toml");
    let mut owned: BTreeMap<String, String> = match fs::read_to_string(&state) {
        Ok(text) => toml::from_str(&text).map_err(io::Error::other)?,
        Err(e) if e.kind() == io::ErrorKind::NotFound => BTreeMap::new(),
        Err(e) => return Err(e),
    };
    let reg = |action: &str, name: &str, args: &[&str]| {
        let mut cmd = Command::new(wine.get_program());
        for (key, value) in wine.get_envs() {
            if let Some(v) = value {
                cmd.env(key, v);
            } else {
                cmd.env_remove(key);
            }
        }
        if wine.get_envs().any(|(key, _)| key == "PROTONPATH") {
            cmd.arg(prefix.join("drive_c/windows/system32/reg.exe"));
        } else {
            cmd.arg(r"C:\windows\system32\reg.exe");
        }
        cmd.current_dir(prefix)
            .args([action, r"HKCU\Software\Wine\Fonts\Replacements", "/v", name])
            .args(args)
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output()
    };
    // Remove only entries created by this prefix's LOLI session and still unchanged.
    for name in owned
        .keys()
        .chain(wanted.keys())
        .cloned()
        .collect::<BTreeSet<_>>()
    {
        let result = reg("query", &name, &[])?;
        let matches = |target: &str| {
            let suffix = format!("    REG_SZ    {target}");
            String::from_utf8_lossy(&result.stdout)
                .lines()
                .any(|line| line.ends_with(&suffix))
        };
        if result.status.success() {
            if wanted.get(&name).is_some_and(|v| matches(v)) {
                continue;
            }
            if owned.get(&name).is_some_and(|v| matches(v)) {
                if !reg("delete", &name, &["/f"])?.status.success() {
                    return Err(io::Error::other(fmt_ui!(
                        "Cannot remove font mapping {name}",
                        "无法清除字体映射 {name}"
                    )));
                }
            } else if wanted.contains_key(&name) {
                return Err(io::Error::other(fmt_ui!(
                    "Kept externally managed font mapping {name}",
                    "字体映射 {name} 由外部管理，已保留原值"
                )));
            }
        } else if result.status.code() != Some(1) {
            return Err(io::Error::other(fmt_ui!(
                "Cannot read font mapping {name}",
                "无法查询字体映射 {name}"
            )));
        }
        owned.remove(&name);
        if let Some(target) = wanted.get(&name) {
            if !reg("add", &name, &["/d", target])?.status.success() {
                return Err(io::Error::other(fmt_ui!(
                    "Cannot set font mapping {name}",
                    "无法设置字体映射 {name}"
                )));
            }
            owned.insert(name, target.clone());
        }
        crate::menu::write_toml(&state, &owned)?;
    }
    Ok(())
}
