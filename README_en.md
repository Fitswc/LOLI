# GalgameEverywhere (LOLI)

[简体中文](README.md) · **English**

LOLI lets you play Windows visual novels in an SSH terminal. Wine runs the game on a headless Linux server. Your terminal displays the game and sends keyboard and mouse input. You can detach and resume the same session from another device.

## Set up the server

- **Server** — Run LOLI as a regular user with a working systemd user session. User services must be able to create private mount and network namespaces. Game sessions have no external network access. Wine prefixes do not restrict access to server files, so only run games you trust.
- **Client** — Use SSH and a terminal that supports Kitty Graphics or Sixel. Audio is optional and requires a local player.

These commands target Ubuntu 26.04. Install a recent stable Rust toolchain with Cargo, put the game files on the server, and run the following from the repository root on the server.

```bash
sudo apt update
sudo apt install build-essential curl patch python3 libssl-dev zlib1g-dev libsixel-dev \
  sway xwayland wayvnc wine wine64 fonts-wine fonts-noto-cjk

cargo build --release --locked
bash scripts/build-farsee.sh
install -Dm755 -t "$HOME/.local/bin" target/release/loli target/farsee
export PATH="$HOME/.local/bin:$PATH"
systemctl --user is-system-running
loli doctor
```

The build script downloads and verifies a pinned version of farsee, then applies the Unix socket and Sixel patches. Make sure `~/.local/bin` stays on your `PATH` after you log in again. The `doctor` command checks for executables only. It cannot verify terminal graphics or game compatibility.

## Start your first game

1. Run `ssh -t player@server` locally, replacing the username and host with your own. Run `loli menu` after login. Enter `Z` in the library to switch languages, or use `LOLI_UI_LANG=en loli menu` to start in English.
2. Enter `A` and press Enter. Supply a game ID and the absolute path to the EXE on the server. Paste the path without quotes in the menu. IDs can contain letters, digits, underscores, and hyphens. They cannot start with a hyphen.
3. Enter `P` in game settings to play. Games start at `1280x720` with audio off by default. Use `2` for resolution and `3` for audio. Changes take effect on the next launch.

You can also start a game directly on the server. Replace the example path with your own.

```bash
loli play story --size 1280x720 -- "$HOME/Games/Story/game.exe"
```

Each game has its own Wine prefix. The first launch maps the folder containing the EXE to `C:\Game`. Use a different ID for each folder. Settings and prefixes live in `~/.local/share/loli/` by default, or in `$XDG_DATA_HOME/loli/` if `XDG_DATA_HOME` is an absolute path.

For routine play, select a game number and press `P`. Press `X` for advanced settings and `B` to go back. Use `C` for automatic compatibility trials, `F` for video and frame rate, and `E` for this game's environment. Existing setting numbers and library shortcuts `V`, `C` and `F` still work.

## Detach, resume and stop

Each Linux user can run one background game at a time. Press `Ctrl+]`, release it, then press `q` to leave the game running. In the library, `Q` closes the menu only. Save and quit inside the game when possible. If the game hangs, press `S` in the library, check the game ID and type `y` to stop your background game. Enter cancels. **Stopping the session can lose unsaved progress.**

| Task | Run on the server |
| --- | --- |
| Check the current session | `loli status` |
| Stop your current game | `loli stop` asks for confirmation. Scripts can skip the prompt with `loli stop --yes` |
| Resume video and input | `loli attach` or `R` in the library |
| List registered games and existing prefixes | `loli list` |
| Inspect startup failures | `journalctl --user -u loli-game` |

To keep the game running after all SSH connections close, check `loginctl show-user "$USER" -p Linger`. If it reports `no`, systemd may stop your services after the last logout. You can run `loginctl enable-linger "$USER"` if needed. This affects all user services for that account. Save regularly because a server restart ends the game process.

## Manage environments (prefixes)

Press `T` then `E` in the library to list environments, including older prefixes without a registered EXE. Select a game and press `E` for its environment type, disk usage and path. Use `1` to preview deletion, `2` to repair dependencies for the registered game's selected runtime, or `D` to delete an environment.

**Deletion permanently removes saves inside the selected prefix.** Back up saves first and close games and management tasks. External game files, registrations, other prefixes and shared runtimes are kept. LOLI clears the matching graphics installation record and invalidates old recommendations. Starting again can recreate the prefix. You may need to reinstall dependencies. To reset settings only, use `0` in advanced settings.

```bash
loli prefix list
loli prefix delete story --dry-run
loli prefix delete story --wine
loli prefix delete story --proton --dry-run
```

If both types exist, choose one in the menu or pass `--wine` or `--proton`. Preview leaves files unchanged. To delete, type the exact game ID. Enter cancels. Hard links can reduce the space actually freed.

## Optional audio

Install the audio tools and check dependencies on the server.

```bash
sudo apt install pipewire-bin pipewire-pulse wireplumber pulseaudio-utils ffmpeg
loli doctor --audio
```

Before launching, turn on audio in game setting `3` or append `-audio_on` to the end of the `loli play` command. Once the game starts, open a **second terminal on your local device** and connect with the same account. This example requires a local copy of `ffplay` and a shell that supports binary pipes.

```bash
ssh -T player@server '~/.local/bin/loli audio' | ffplay -nodisp -autoexit -f ogg pipe:0
```

## Troubleshooting

- **No picture** — Connect directly over SSH from a Kitty Graphics or Sixel terminal. Intermediate programs may filter terminal control sequences. If bandwidth is limited, try `960x540` or use `F` in the library to lower the frame rate cap.
- **The game fails to start or cannot find its files** — Use `V` in the library to manage runtimes and `C` for compatibility settings. If the game expects a specific working directory, run `loli cwd story game` to set it to `C:\Game`, then relaunch. Use `loli cwd story --reset` to restore the default.
