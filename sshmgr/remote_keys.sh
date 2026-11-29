#!/bin/sh
# Edit only the requested OpenSSH key in this account. Invoked over SSH stdin.
set -eu
export LC_ALL=C PATH=/usr/bin:/bin
umask 077
action=$1 public=$2 file=authorized_keys
fail() { echo "AUTODL_KEYS_ERROR $1"; exit 1; }
ok() { echo AUTODL_AUTHORIZED_KEYS_OK; exit 0; }
case "$action" in add|remove) ;; *) exit 2 ;; esac

cd -- "$HOME"
[ ! -L .ssh ] || fail directory
if [ ! -e .ssh ] && [ "$action" = remove ]; then ok; fi
mkdir -p .ssh
cd .ssh
uid=$(id -u)
[ "$(stat -c %u .)" = "$uid" ] || fail directory
mode=$(stat -c %a .)
if [ "$action" = add ] && [ "$mode" != 700 ] && chmod 700 .; then
    mode=700
fi
[ $((0$mode & 022)) -eq 0 ] || fail directory

work= lockdir=
cleanup() {
    if [ -n "$work" ]; then rm -rf -- "$work"; fi
    if [ -n "$lockdir" ]; then rmdir -- "$lockdir"; fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

lock_keys() {
    if command -v flock >/dev/null; then
        exec 9<.
        timeout 8 flock -x 9 && return
        case $? in 124|137|143) fail busy ;; esac
    fi
    # Some shared filesystems do not support flock on directories.
    tries=8
    until mkdir .autodl-authorized-keys.lock 2>/dev/null; do
        [ -d .autodl-authorized-keys.lock ] && [ "$tries" -gt 0 ] || fail busy
        tries=$((tries - 1))
        sleep 1
    done
    lockdir=.autodl-authorized-keys.lock
}
check_file() {
    [ ! -L "$file" ] || fail file
    if [ -e "$file" ]; then
        [ -f "$file" ] && [ "$(stat -c '%u:%h' "$file")" = "$uid:1" ] || fail file
    fi
}
lock_keys
check_file
source=$file
if [ ! -e "$file" ]; then
    [ "$action" = add ] || ok
    source=/dev/null
fi
tmpdir=.
# A bind mount has its own mount ID, even when both paths are on the same device.
if [ "$source" != /dev/null ] && awk '
    $1 == "mnt_id:" { if (FNR == NR) parent = $2; else mounted = ($2 != parent) }
    END { exit !(parent && mounted) }
' /proc/self/fdinfo/7 /proc/self/fdinfo/8 2>/dev/null 7<. 8<"$file"; then
    tmpdir=/tmp
fi
work=$(mktemp -d "$tmpdir/.autodl-keys.XXXXXXXX")
cat "$source" > "$work/before"

# Keep options and comments intact, including CRLF and an unterminated last line.
# Save the byte ranges of matches in case the file itself is a mount point.
awk -v BINMODE=3 -v key="$public" -v action="$action" -v dir="$work" -v lf="$(wc -l < "$work/before")" '
    BEGIN { split(key, target, " "); spans = dir "/spans"; append = dir "/append" }
    function matches(row, fields) {
        sub(/^[ \t]+/, "", row)
        if (row ~ /^#/ || !match(row, /^([^" \t\r]|"([^"\\]|\\.)*")+/)) return 0
        if (substr(row, 1, RLENGTH) != target[1]) row = substr(row, RLENGTH + 1)
        sub(/^[ \t]+/, "", row)
        split(row, fields, /[ \t\r]+/)
        return fields[1] == target[1] && fields[2] == target[2]
    }
    {
        hit = matches($0)
        if (hit) { found = 1; printf "%.0f %d\n", offset, length($0) > spans }
        if (!hit || action == "add") printf "%s%s", $0, (NR <= lf + 0 ? "\n" : "")
        offset += length($0) + 1
    }
    END {
        if (action == "add" && !found) {
            suffix = (NR > lf + 0 ? "\n" : "") key " autodl-toolkit\n"
            printf "%s", suffix > append
            printf "%s", suffix
        }
    }' "$work/before" > "$work/next"

check_file
if [ "$source" = /dev/null ]; then [ ! -e "$file" ] || fail changed
else cmp -s "$source" "$work/before" || fail changed
fi
if cmp -s "$work/before" "$work/next"; then
    if [ "$action" = add ] && [ "$(stat -c %a "$file")" != 600 ]; then chmod 600 "$file"; fi
    ok
fi
if [ "$tmpdir" = . ]; then
    chmod 600 "$work/next"
    mv -fT "$work/next" "$file" || fail replace
elif [ "$action" = add ]; then
    if [ "$(stat -c %a "$file")" != 600 ]; then chmod 600 "$file"; fi
    cat "$work/append" >> "$file"
else
    # A file mount cannot be renamed. Overwrite only matching rows, leaving its inode and other keys intact.
    while read -r offset length; do
        printf '#%*s' "$((length - 1))" '' > "$work/row"
        dd if="$work/row" of="$file" bs=1 seek="$offset" conv=notrunc
    done < "$work/spans"
fi
ok
