//! Interactive SSH pages. Keep command output and the audio stream unformatted.
use std::sync::atomic::{AtomicBool, Ordering};
use std::{env, fmt::Display};

static CHINESE: AtomicBool = AtomicBool::new(false);

pub fn set_chinese(on: bool) {
    CHINESE.store(on, Ordering::Relaxed);
}

pub fn chinese() -> bool {
    CHINESE.load(Ordering::Relaxed)
}

pub fn tr<'a>(en: &'a str, zh: &'a str) -> &'a str {
    if chinese() { zh } else { en }
}

macro_rules! fmt_ui {
    ($en:literal, $zh:literal $(, $arg:expr)* $(,)?) => {
        if crate::ui::chinese() {
            format!($zh $(, $arg)*)
        } else {
            format!($en $(, $arg)*)
        }
    };
}
pub(crate) use fmt_ui;

fn ansi() -> bool {
    env::var("TERM").is_ok_and(|term| !term.is_empty() && term != "dumb")
}

pub fn style(value: impl Display, code: &str) -> String {
    if ansi() && env::var_os("NO_COLOR").is_none() {
        format!("\x1b[{code}m{value}\x1b[0m")
    } else {
        value.to_string()
    }
}

pub fn key(value: impl Display) -> String {
    style(format_args!("[{value}]"), "1;36")
}

// Reserve two cells for non-ASCII characters in user data.
fn cells(text: &str) -> usize {
    text.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum()
}

fn fit(text: &str, width: usize) -> String {
    if cells(text) <= width {
        return text.into();
    }
    let mut left = width.saturating_sub(2);
    let mut short = String::new();
    for c in text.chars() {
        let n = if c.is_ascii() { 1 } else { 2 };
        if n > left {
            break;
        }
        left -= n;
        short.push(c);
    }
    short.push_str("..");
    short
}

pub struct Page {
    width: usize,
}

pub fn screen(title: &str) -> Page {
    let width = crate::terminal::columns().saturating_sub(1).min(96);
    let clear = if ansi() { "\x1b[2J\x1b[H" } else { "\n" };
    println!("{clear}{}  /  {}", style("LOLI", "1;36"), style(title, "1"));
    Page { width }
}

impl Page {
    pub fn section(&self, title: &str) {
        if self.width >= 57 {
            println!();
        }
        let rule = "-".repeat(self.width.saturating_sub(cells(title) + 2));
        println!("{}  {}", style(title, "1"), style(rule, "2"));
    }

    pub fn grid(&self, items: &[(&str, &str)]) {
        let cols = (self.width / 19).clamp(1, 3);
        for row in items.chunks(cols) {
            for (i, (k, label)) in row.iter().enumerate() {
                print!("{} {label}", key(k));
                if i + 1 < row.len() {
                    let used = cells(k) + 3 + cells(label);
                    print!(
                        "{}",
                        " ".repeat((self.width / cols).saturating_sub(used).max(1))
                    );
                }
            }
            println!();
        }
    }

    pub fn field(&self, n: usize, label: &str, value: &str) {
        let gap = 12usize.saturating_sub(cells(label)).max(1);
        let value = if value.is_empty() {
            tr("Not set", "未设置")
        } else {
            value
        };
        println!(
            "{}{} {label}{}{value}",
            if n < 10 { " " } else { "" },
            key(n),
            " ".repeat(gap),
            value = fit(value, self.width.saturating_sub(17))
        );
    }

    pub fn game(&self, n: usize, id: &str, summary: &str) {
        let room = self.width.min(76).saturating_sub(22);
        let id = fit(id, room);
        let pad = room.saturating_sub(cells(&id)) + 2;
        println!("{} {id}{}{summary}", key(n), " ".repeat(pad));
    }
}

#[test]
fn mixed_names_fit_terminal_columns() {
    assert_eq!(fit("故事A", 5), "故事A");
    assert_eq!(fit("故事A很长", 6), "故事..");
    assert_eq!(fit("ABC故事", 6), "ABC..");
}
