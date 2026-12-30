#!/bin/sh
# Pi installer. Read only PI_MODE from the env file, never source it as shell code.
set -eu
umask 077
cd "$(dirname "$0")"

usage() {
    printf '%s\n' '用法: ./install.sh [--check] [standalone|thunder|motrix|both]'
}

check=0
requested=
for arg in "$@"; do
    case "$arg" in
        --check) check=1 ;;
        -h|--help) usage; exit 0 ;;
        standalone|thunder|motrix|both)
            if [ -n "$requested" ]; then usage >&2; exit 2; fi
            requested=$arg ;;
        *) usage >&2; exit 2 ;;
    esac
done

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    printf '%s\n' '请先安装 Docker 和 Docker Compose 插件。' >&2
    exit 1
fi
if [ ! -f compose.yaml ] || [ ! -f .env.example ]; then
    printf '%s\n' '缺少 compose.yaml 或 .env.example，请从完整的 Pi 发布包运行。' >&2
    exit 1
fi

env_file=.env.example
saved=
if [ -L .env ] || { [ -e .env ] && [ ! -f .env ]; }; then
    printf '%s\n' '.env 应为本目录中的普通文件。' >&2
    exit 1
elif [ -f .env ]; then
    env_file=.env
    saved=$(awk '/^[[:space:]]*PI_MODE[[:space:]]*=/ {
        sub(/^[^=]*=[[:space:]]*/, ""); sub(/[[:space:]]*#.*/, "")
        gsub(/[[:space:]"\047]/, ""); print
    }' .env)
fi
mode=${requested:-${PI_MODE:-${saved:-standalone}}}
case "$mode" in
    standalone|thunder|motrix|both) ;;
    *) printf '%s\n' 'PI_MODE 必须为 standalone、thunder、motrix 或 both。' >&2; exit 2 ;;
esac
export PI_MODE="$mode" COMPOSE_PROFILES="$mode"

pi_compose() {
    if [ -f compose.override.yaml ]; then
        docker compose --env-file "$env_file" -f compose.yaml -f compose.override.yaml "$@"
    else
        docker compose --env-file "$env_file" -f compose.yaml "$@"
    fi
}
pi_compose config --quiet
if [ "$check" -eq 1 ]; then
    printf 'Pi %s 配置通过。启用的服务如下。\n' "$mode"
    pi_compose config --services
    exit 0
fi
if [ "$env_file" = .env ]; then
    if [ "$mode" != "${saved:-standalone}" ]; then
        printf '%s\n' '模式与已有 .env 不同。请先按 docs/INSTALL.md 停止旧组合并修改 PI_MODE。' >&2
        exit 2
    fi
else
    # Do not overwrite a configuration created concurrently.
    (set -C; sed "s/^PI_MODE=.*/PI_MODE=$mode/" .env.example > .env)
    env_file=.env
fi

case "$mode" in
    standalone) set -- pi ;;
    thunder) set -- pi worker thunder ;;
    motrix) set -- pi worker ;;
    both) set -- pi worker thunder ;;
esac
if [ "$mode" != standalone ]; then
    # Docker needs the volume subpath to exist before creating the downloaders.
    pi_compose run --rm --no-deps init-volumes
fi
pending=0
case "$mode" in
    motrix|both)
        # The worker checks engines once a minute. Wait for the first RPC
        # endpoint before starting it, while keeping the web UI independent.
        if ! pi_compose up -d --no-deps --wait --wait-timeout 60 motrix; then
            printf '%s\n' 'Motrix 暂未就绪，继续启动其他服务。请使用 docker compose ps 检查。' >&2
            pending=1
        fi ;;
esac
pi_compose up -d --no-deps "$@"
pi_compose ps
printf '%s\n' '已提交启动。请使用 .env 中 NAS_HOST 对应的地址访问。'
case "$mode" in
    thunder|both) printf '%s\n' '首次使用请在本机迅雷面板完成登录。' ;;
esac
exit "$pending"
