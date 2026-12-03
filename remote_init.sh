set -euo pipefail

PROXY_PORT="${AUTODL_PROXY_PORT:-7897}"
case "$PROXY_PORT" in
    ''|*[!0-9]*) echo "[ERROR] 代理端口必须是数字：$PROXY_PORT"; exit 20 ;;
esac
if [ "$PROXY_PORT" -lt 1 ] || [ "$PROXY_PORT" -gt 65535 ]; then
    echo "[ERROR] 代理端口超出有效范围：$PROXY_PORT"
    exit 20
fi
PROXY_URL="http://127.0.0.1:${PROXY_PORT}"
START_MARKER="# >>> AUTODL MANAGER PROXY >>>"
END_MARKER="# <<< AUTODL MANAGER PROXY <<<"
PATH_START_MARKER="# >>> AUTODL MANAGER CODEX PATH >>>"
PATH_END_MARKER="# <<< AUTODL MANAGER CODEX PATH <<<"

startup_tmp=""
install_dir=""
cleanup_init() {
    if [ -n "$startup_tmp" ]; then rm -f -- "$startup_tmp"; fi
    if [ -n "$install_dir" ]; then rm -rf -- "$install_dir"; fi
}
trap cleanup_init EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Replace a shell startup file without destroying a symlink that points at it.
# Dotfile managers commonly link ~/.bashrc to a file inside a repository; a
# plain `mv` onto the link would replace the link with a regular file and stop
# the repository copy from being updated. Resolve the whole link chain first and
# refuse to touch it when it is too deep, so a rename can never overwrite an
# intermediate link.
MAX_LINK_HOPS=40

resolve_startup_file() {
    target_path="$1"
    hops=0
    # readlink only resolves the final component, so this walks the chain one
    # link at a time and stops with an error instead of renaming onto a link.
    while link_target="$(readlink "$target_path" 2>/dev/null)"; do
        if [ "$hops" -ge "$MAX_LINK_HOPS" ]; then
            echo "[ERROR] 符号链接超过 $MAX_LINK_HOPS 层，拒绝覆盖：$1" >&2
            return 32
        fi
        case "$link_target" in
            /*) target_path="$link_target" ;;
            *) target_path="$(dirname "$target_path")/$link_target" ;;
        esac
        hops=$((hops + 1))
    done
    if [ -L "$target_path" ]; then
        echo "[ERROR] 无法确认符号链接的最终目标，拒绝覆盖：$1" >&2
        return 32
    fi
    printf '%s\n' "$target_path"
}

write_atomically() {
    destination="$1"
    source="$2"
    if [ -L "$destination" ]; then
        echo "[ERROR] 符号链接解析失败，拒绝覆盖：$destination" >&2
        rm -f "$source"
        return 32
    fi
    chmod --reference="$destination" "$source" 2>/dev/null || true
    mv "$source" "$destination"
    startup_tmp=""
}

remove_legacy_proxy_lines() {
    file="$1"
    [ -f "$file" ] || return 0
    destination="$(resolve_startup_file "$file")" || return 32

    # Remove only the exact unmarked exports written by older toolkit versions.
    # User-defined proxy settings with another URL are deliberately preserved.
    # Create the temporary file next to the real target so the final rename
    # stays on one filesystem and remains atomic.
    startup_tmp="$(mktemp "$(dirname "$destination")/.autodl-legacy.XXXXXX")"
    awk -v proxy="$PROXY_URL" -v legacy_proxy="http://127.0.0.1:7897" '
        {
            line=$0
            sub(/^[[:space:]]*/, "", line)
            if (line ~ /^export[[:space:]]+(HTTP_PROXY|HTTPS_PROXY|http_proxy|https_proxy)=/) {
                rhs=line
                sub(/^export[[:space:]]+(HTTP_PROXY|HTTPS_PROXY|http_proxy|https_proxy)=/, "", rhs)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", rhs)
                single=sprintf("%c", 39) proxy sprintf("%c", 39)
                if (rhs == proxy || rhs == legacy_proxy || rhs == "\"" proxy "\"" || rhs == "\"" legacy_proxy "\"" || rhs == single || rhs == sprintf("%c", 39) legacy_proxy sprintf("%c", 39)) next
            }
            if (line ~ /^export[[:space:]]+(NO_PROXY|no_proxy)=/) {
                rhs=line
                sub(/^export[[:space:]]+(NO_PROXY|no_proxy)=/, "", rhs)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", rhs)
                single=sprintf("%c", 39) "localhost,127.0.0.1,::1" sprintf("%c", 39)
                if (rhs == "localhost,127.0.0.1,::1" || rhs == "\"localhost,127.0.0.1,::1\"" || rhs == single) next
            }
            print
        }
    ' "$file" > "$startup_tmp"

    write_atomically "$destination" "$startup_tmp"
}

proxy_port_open() {
    # Bash /dev/tcp avoids depending on ss, nc or netcat, which are not
    # installed in every minimized AutoDL image.
    bash -c 'exec 9<>/dev/tcp/127.0.0.1/'"$PROXY_PORT" >/dev/null 2>&1
}

read_managed_proxy_urls() {
    # Read only literal URLs in complete owned blocks; never execute user dotfiles.
    # Keep previous URLs in these blocks so shells opened before several rotations
    # can still have their stale inherited environment cleaned on the next startup.
    local file
    for file in "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
        [ -f "$file" ] || continue
        awk -v start="$START_MARKER" -v end="$END_MARKER" \
            -v path_start="$PATH_START_MARKER" -v path_end="$PATH_END_MARKER" '
            $0 == start || $0 == path_start { block=$0; urls=""; next }
            $0 == end || $0 == path_end {
                if ((block == start && $0 == end) || (block == path_start && $0 == path_end)) printf "%s", urls
                block=""; urls=""; next
            }
            block {
                value=$0
                sub(/^[[:space:]]+/, "", value)
                if (value ~ /^export[[:space:]]+(HTTP_PROXY|HTTPS_PROXY|http_proxy|https_proxy)=/) {
                    sub(/^export[[:space:]]+(HTTP_PROXY|HTTPS_PROXY|http_proxy|https_proxy)=/, "", value)
                    sub(/[[:space:]]+$/, "", value)
                    quote=substr(value, 1, 1)
                    if ((quote == "\"" || quote == sprintf("%c", 39)) && substr(value, length(value), 1) == quote)
                        value=substr(value, 2, length(value)-2)
                } else if (value ~ /^# AUTODL MANAGED PROXY URL: /) {
                    sub(/^# AUTODL MANAGED PROXY URL: /, "", value)
                } else next
                if (value ~ /^http:\/\/127\.0\.0\.1:[0-9]+$/) {
                    port=value
                    sub(/^.*:/, "", port)
                    if (length(port) <= 5 && port+0 >= 1 && port+0 <= 65535) urls=urls value "\n"
                }
            }
        ' "$file"
    done
}

clear_managed_proxy_environment() {
    local variable url
    for variable in HTTP_PROXY HTTPS_PROXY http_proxy https_proxy; do
        for url in "${MANAGED_PROXY_URLS[@]}"; do
            if [ "${!variable:-}" = "$url" ]; then
                unset "$variable"
                [ "${NO_PROXY:-}" != "localhost,127.0.0.1,::1" ] || unset NO_PROXY
                [ "${no_proxy:-}" != "localhost,127.0.0.1,::1" ] || unset no_proxy
                break
            fi
        done
    done
}

emit_proxy_environment() {
    local variable url separator
    for url in "${MANAGED_PROXY_URLS[@]}"; do
        printf '# AUTODL MANAGED PROXY URL: %s\n' "$url"
    done
    printf '%s\n' \
        "if bash -c 'exec 9<>/dev/tcp/127.0.0.1/$PROXY_PORT' >/dev/null 2>&1; then" \
        "    export HTTP_PROXY=\"$PROXY_URL\"" \
        "    export HTTPS_PROXY=\"$PROXY_URL\"" \
        '    export http_proxy="$HTTP_PROXY"' \
        '    export https_proxy="$HTTPS_PROXY"' \
        '    export NO_PROXY="localhost,127.0.0.1,::1"' \
        '    export no_proxy="$NO_PROXY"' \
        'else'
    # POSIX-compatible snippets also work when .profile is sourced by /bin/sh.
    for variable in HTTP_PROXY HTTPS_PROXY http_proxy https_proxy; do
        printf '    case "${%s:-}" in\n        ' "$variable"
        separator=""
        for url in "${MANAGED_PROXY_URLS[@]}"; do
            printf "%s'%s'" "$separator" "$url"
            separator='|'
        done
        printf ')\n            unset %s\n' "$variable"
        printf '%s\n' \
            '            [ "${NO_PROXY:-}" != "localhost,127.0.0.1,::1" ] || unset NO_PROXY' \
            '            [ "${no_proxy:-}" != "localhost,127.0.0.1,::1" ] || unset no_proxy' \
            '            ;;' '    esac'
    done
    printf '%s\n' 'fi'
}

write_proxy_block() {
    file="$1"
    destination="$(resolve_startup_file "$file")" || return 32
    touch "$file"

    has_start=0
    has_end=0
    if grep -Fqx "$START_MARKER" "$file"; then has_start=1; fi
    if grep -Fqx "$END_MARKER" "$file"; then has_end=1; fi
    if [ "$has_start" -ne "$has_end" ]; then
        echo "[ERROR] 检测到不完整的代理管理标记：$file"
        return 30
    fi

    startup_tmp="$(mktemp "$(dirname "$destination")/.autodl-proxy.XXXXXX")"
    {
        printf '%s\n' "$START_MARKER"
        emit_proxy_environment
        printf '%s\n' 'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac' "$END_MARKER"
        awk -v start="$START_MARKER" -v end="$END_MARKER" '
            $0 == start { skip=1; next }
            $0 == end   { skip=0; next }
            !skip       { print }
        ' "$file"
    } > "$startup_tmp"

    write_atomically "$destination" "$startup_tmp"
}

# Keep a PATH entry before the non-interactive early-return in common
# .bashrc files (the proxy block above does this), and add a second,
# block at the end so login scripts cannot overwrite the proxy used by Codex.
write_codex_path_block() {
    file="$1"
    destination="$(resolve_startup_file "$file")" || return 32
    touch "$file"

    has_start=0
    has_end=0
    if grep -Fqx "$PATH_START_MARKER" "$file"; then has_start=1; fi
    if grep -Fqx "$PATH_END_MARKER" "$file"; then has_end=1; fi

    if [ "$has_start" -ne "$has_end" ]; then
        echo "[ERROR] 检测到不完整的 Codex PATH 管理标记：$file"
        return 31
    fi

    startup_tmp="$(mktemp "$(dirname "$destination")/.autodl-path.XXXXXX")"
    awk -v start="$PATH_START_MARKER" -v end="$PATH_END_MARKER" '
        $0 == start { skip=1; next }
        $0 == end   { skip=0; next }
        !skip       { print }
    ' "$file" > "$startup_tmp"

    {
        printf '%s\n' "$PATH_START_MARKER"
        emit_proxy_environment
        printf '%s\n' 'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac' "$PATH_END_MARKER"
    } >> "$startup_tmp"

    write_atomically "$destination" "$startup_tmp"
}

# Migrate only exact unmarked exports from older toolkit releases. Keep all
# unrelated user shell configuration intact, including custom proxy URLs.
if [ "${AUTODL_REQUIRE_PROXY:-0}" = 1 ] && ! proxy_port_open; then
    echo "[ERROR] 远端备用代理端口 $PROXY_PORT 已断开。请在工作台重新连接实例后继续初始化。"
    exit 23
fi

# Collect ownership before rewriting any block or removing legacy export lines.
MANAGED_PROXY_URLS=("$PROXY_URL")
while IFS= read -r managed_url; do
    [ "$managed_url" = "$PROXY_URL" ] || MANAGED_PROXY_URLS+=("$managed_url")
done < <(read_managed_proxy_urls | LC_ALL=C sort -u)

for startup_file in "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
    remove_legacy_proxy_lines "$startup_file"
done

write_proxy_block "$HOME/.bashrc"
write_codex_path_block "$HOME/.bashrc"

# Follow Bash's login-file precedence: .bash_profile, .bash_login, then .profile.
if [ -f "$HOME/.bash_profile" ]; then
    LOGIN_SHELL_FILE="$HOME/.bash_profile"
elif [ -f "$HOME/.bash_login" ]; then
    LOGIN_SHELL_FILE="$HOME/.bash_login"
else
    LOGIN_SHELL_FILE="$HOME/.profile"
fi

write_proxy_block "$LOGIN_SHELL_FILE"
write_codex_path_block "$LOGIN_SHELL_FILE"

if proxy_port_open; then
    export HTTP_PROXY="$PROXY_URL"
    export HTTPS_PROXY="$PROXY_URL"
    export http_proxy="$PROXY_URL"
    export https_proxy="$PROXY_URL"
    export NO_PROXY="localhost,127.0.0.1,::1"
    export no_proxy="$NO_PROXY"
    echo "[OK] 远程代理端口可连接；当前初始化进程已启用代理。"
elif [ "${AUTODL_REQUIRE_PROXY:-0}" = 1 ]; then
    echo "[ERROR] 远端备用代理端口 $PROXY_PORT 已断开。请在工作台重新连接实例后继续初始化。"
    exit 23
else
    clear_managed_proxy_environment
    echo "[WARN] 远程代理端口 $PROXY_PORT 当前不可连接；本次 Shell 不启用管理器代理变量。"
fi
export PATH="$HOME/.local/bin:$PATH"

echo "[OK] Shell 启动配置已改为动态检测代理端口，仅端口可连接时启用代理变量。"
echo "[OK] Codex PATH 已在 Shell 初始化末尾配置（幂等更新）。"

if ! command -v codex >/dev/null 2>&1; then
    echo "[INFO] 未检测到 Codex CLI，开始安装官方独立版本..."
    if ! command -v curl >/dev/null 2>&1; then
        echo "[ERROR] 服务器没有 curl，请先安装 curl 后重试。"
        exit 21
    fi
    install_dir="$(mktemp -d "${TMPDIR:-/tmp}/autodl-codex.XXXXXXXX")"
    installer="$install_dir/install.sh"
    curl -fsSL --connect-timeout 20 https://raw.githubusercontent.com/openai/codex/main/scripts/install/install.sh -o "$installer"
    # 官方安装器把单个安装包下载硬编码为 300 秒；慢速网络下 200MB 的包会在
    # 下到一半时超时并反复重试。这里只放宽超时，不改动安装逻辑。
    if grep -q '^RELEASES_ASSET_TIMEOUT=300$' "$installer"; then
        sed -i 's/^RELEASES_ASSET_TIMEOUT=300$/RELEASES_ASSET_TIMEOUT=3600/' "$installer"
        echo "[INFO] 已将 Codex 安装器下载超时从 300 秒调整为 3600 秒，避免慢速网络下反复超时。"
    fi
    # 只拦截 Codex 安装包的下载：真正的 curl 仍由官方安装器调用，包装器只
    # 额外每秒报告一次文件大小。匹配不到、HEAD 失败或包装器出错时，安装器
    # 仍然走原来的 curl，进度展示永远不会影响安装结果。
    real_curl="$(command -v curl)"
    progress_bin="$install_dir/codex-progress-bin"
    mkdir "$progress_bin"
    cat > "$progress_bin/curl" <<'WRAPPER'
#!/bin/bash
# 下载进度包装器：真实下载交给原始 curl，本脚本只读取 -o 文件大小并输出
# CODEX_PROGRESS <done> <total>。其它 curl 请求原样透传。
real_curl="${AUTODL_INSTALL_CURL:?}"
out=""; url=""; mon=""; curl_pid=""
args=("$@")
forward=()
for ((i=0; i<${#args[@]}; i++)); do
    arg="${args[i]}"
    case "$arg" in
        -o|--output)
            forward+=("$arg")
            if [ $((i+1)) -lt ${#args[@]} ]; then
                out="${args[i+1]}"
                forward+=("$out")
                i=$((i+1))
            fi
            ;;
        --output=*)
            out="${arg#--output=}"
            forward+=(--output "$out")
            ;;
        -o?*)
            out="${arg#-o}"
            forward+=("$arg")
            ;;
        --url=*)
            url="${arg#--url=}"
            forward+=(--url "$url")
            ;;
        --url)
            forward+=("$arg")
            if [ $((i+1)) -lt ${#args[@]} ]; then
                url="${args[i+1]}"
                forward+=("$url")
                i=$((i+1))
            fi
            ;;
        http://*|https://*)
            url="$arg"
            forward+=("$arg")
            ;;
        *)
            forward+=("$arg")
            ;;
    esac
done

cleanup() {
    if [ -n "$curl_pid" ]; then
        kill "$curl_pid" 2>/dev/null || true
    fi
    if [ -n "$mon" ]; then
        kill "$mon" 2>/dev/null || true
        wait "$mon" 2>/dev/null || true
        mon=""
    fi
}
trap cleanup EXIT
trap 'cleanup; exit 129' HUP
trap 'cleanup; exit 143' TERM
trap 'cleanup; exit 130' INT

case "$url" in
    *codex-package*x86_64-unknown-linux-musl.tar.gz*)
        if [ -z "$out" ]; then exec "$real_curl" "${forward[@]}"; fi
        headers="$("$real_curl" -fsSI -L --connect-timeout 5 --max-time 10 \
            -w '\nHTTP_STATUS:%{http_code}\n' "$url" 2>/dev/null)"
        status=$(printf '%s\n' "$headers" | sed -n 's/^HTTP_STATUS://p' | tail -1)
        total=$(printf '%s\n' "$headers" | tr -d '\r' \
            | awk 'tolower($1)=="content-length:" {v=$2} END{print v}')
        case "$status" in 200|206) ;; *) total=0 ;; esac
        case "$total" in ''|*[!0-9]*) total=0 ;; esac
        (
            while kill -0 "$$" 2>/dev/null; do
                size=$(stat -c %s "$out" 2>/dev/null || echo 0)
                case "$size" in ''|*[!0-9]*) size=0 ;; esac
                echo "CODEX_PROGRESS $size $total"
                sleep 1
            done
        ) &
        mon=$!
        "$real_curl" "${forward[@]}" &
        curl_pid=$!
        wait "$curl_pid"
        rc=$?
        curl_pid=""
        kill "$mon" 2>/dev/null || true
        wait "$mon" 2>/dev/null || true
        mon=""
        size=$(stat -c %s "$out" 2>/dev/null || echo 0)
        case "$size" in ''|*[!0-9]*) size=0 ;; esac
        echo "CODEX_PROGRESS $size $total"
        exit "$rc"
        ;;
esac
exec "$real_curl" "${forward[@]}"
WRAPPER
    chmod +x "$progress_bin/curl"
    echo "[INFO] 正在下载并安装 Codex CLI。"
    install_status=0
    CODEX_INSTALLER_USE_RELEASES_OPENAI_COM="${CODEX_INSTALLER_USE_RELEASES_OPENAI_COM:-0}" \
        AUTODL_INSTALL_CURL="$real_curl" PATH="$progress_bin:$PATH" sh "$installer" <<< n || install_status=$?
    if [ "$install_status" -ne 0 ]; then
        echo "[ERROR] Codex CLI 安装失败（退出码 $install_status）。"
        exit "$install_status"
    fi
    export PATH="$HOME/.local/bin:$PATH"
    hash -r
else
    echo "[OK] 已检测到 Codex CLI，跳过重复安装。"
fi

if ! command -v codex >/dev/null 2>&1 && [ -x "$HOME/.local/bin/codex" ]; then
    export PATH="$HOME/.local/bin:$PATH"
    hash -r
fi

if command -v codex >/dev/null 2>&1; then
    echo "[INFO] Codex 版本：$(codex --version)"
else
    echo "[ERROR] Codex 安装后仍未找到 codex 命令。"
    exit 22
fi

# Verify fresh shells, not merely this initialization process.
verify_codex_in_shell() {
    label="$1"
    shift
    # Verify the exports from a fresh shell, without inheriting our own proxy.
    probe='command -v codex >/dev/null || exit 1
        printf "AUTODL_CODEX_FOUND\n"
        [ "$HTTP_PROXY" = "$1" ] && [ "$HTTPS_PROXY" = "$1" ] &&
        [ "$http_proxy" = "$1" ] && [ "$https_proxy" = "$1" ] &&
        printf "AUTODL_CODEX_PROXY_OK\n"'
    check=(env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy "$@" "$probe" bash "$PROXY_URL")
    if command -v timeout >/dev/null 2>&1; then
        output="$(timeout 10 "${check[@]}" 2>/dev/null || true)"
    else
        output="$("${check[@]}" 2>/dev/null || true)"
    fi
    if grep -Fxq AUTODL_CODEX_PROXY_OK <<< "$output"; then
        echo "[OK] $label 可以找到 Codex，代理环境指向 $PROXY_URL。"
    elif grep -Fxq AUTODL_CODEX_FOUND <<< "$output"; then
        echo "[WARN] $label 可以找到 Codex，但未取得当前端口 $PROXY_PORT 的完整代理环境。"
    else
        echo "[WARN] $label 未能验证 Codex，请检查对应 Shell 启动文件。"
    fi
}

echo "[INFO] 验证新 Shell 会话中的 Codex PATH 和代理环境..."
verify_codex_in_shell "交互式 Bash" bash -ic
verify_codex_in_shell "登录 Bash" bash -lc

if command -v nvidia-smi >/dev/null 2>&1; then
    echo "[INFO] GPU 信息："
    nvidia-smi --query-gpu=name,memory.total --format=csv,noheader || true
else
    echo "[INFO] 当前实例未检测到 NVIDIA GPU（可能是 CPU 实例）。"
fi

echo "[INFO] 磁盘空间："
df -h / "$HOME" 2>/dev/null || true
echo "REMOTE_INIT_DONE"
