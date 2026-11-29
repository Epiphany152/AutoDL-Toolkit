"""在 AutoDL 的 Linux 端执行。只编辑登录用户 authorized_keys 中指定的公钥。"""
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


def edit_keys(content, action, public):
    if action not in ("add", "remove") or not re.fullmatch(
        rb"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+=*", public
    ):
        raise ValueError("Invalid public key operation")
    key_type, blob = public.split()
    kept = []
    found = False
    for line in content.splitlines(keepends=True):
        row = line.lstrip()
        # OpenSSH 允许第一列为含带引号空格的选项；不要在行尾注释中搜索公钥。
        first = re.match(rb'(?:[^"\s]|"(?:\\.|[^"\\])*")+', row)
        fields = row.split(None, 2)
        if first and not row.startswith(b"#") and first.group() != key_type:
            fields = row[first.end():].split(None, 2)
        if not row.startswith(b"#") and fields[:2] == [key_type, blob]:
            found = True
            if action == "remove":
                continue
        kept.append(line)
    if action == "add" and not found:
        if content and not content.endswith(b"\n"):
            kept.append(b"\n")
        kept.append(public + b" autodl-toolkit\n")
    return b"".join(kept)


def update_file(path, action, public, owner):
    try:
        info = path.lstat()
    except FileNotFoundError:
        before = b""
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1:
            raise ValueError("Unsafe authorized_keys")
        before = path.read_bytes()
    after = edit_keys(before, action, public)
    if before == after:
        if action == "add":
            path.chmod(0o600)
        return
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(after)
        os.replace(temp, path)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def update(directory, action, public):
    import fcntl  # AutoDL Linux

    directory.mkdir(mode=0o700, exist_ok=True)
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        owner = os.geteuid()
        if os.fstat(lock).st_uid != owner:
            raise ValueError("Unsafe .ssh directory")
        if action == "add":
            os.fchmod(lock, 0o700)
        update_file(directory / "authorized_keys", action, public, owner)
    finally:
        os.close(lock)


if __name__ == "__main__":
    update(Path.home() / ".ssh", sys.argv[1], sys.argv[2].encode("ascii"))
    print("AUTODL_AUTHORIZED_KEYS_OK")
