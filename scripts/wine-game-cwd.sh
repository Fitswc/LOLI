#!/bin/sh
# Keep Windows relative paths on the same drive as the EXE, and wait for the game.
if [ "$1" = start ] || [ "$1" = 'C:\windows\system32\reg.exe' ]; then exec wine "$@"; fi
exec wine start /wait /d 'C:\Game' "$@"
