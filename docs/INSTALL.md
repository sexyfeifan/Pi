# 安装 Pi · 派

第一次体验建议用 `standalone`。只启动 Pi，打开 [http://localhost:8766](http://localhost:8766)，无需 115 账号。需要本地下载时再选择下载器。

## 1. 准备

使用支持 Linux 容器的 Docker 和 Docker Compose 插件。下载模式会用到 [卷子目录挂载](https://docs.docker.com/engine/storage/volumes/#mount-a-volume-subdirectory)，建议选用 Docker Engine 28 或更新版本和 Compose 2.35 或更新版本。安装脚本使用 POSIX shell，Windows 可在启用了 Docker 集成的 WSL 中运行。

下载发布包并解压，或克隆仓库。在包含 `compose.yaml`、`.env.example`、`install.sh` 的目录执行命令。默认 Compose 项目名为 `pi`。如果已有同名项目，先为新实例指定独立的 `COMPOSE_PROJECT_NAME` 和端口。

```sh
docker version
docker compose version
./install.sh --check standalone
```

`--check` 只检查 Compose 配置和服务清单，不下载镜像、不写配置、不启动服务。解压后如未保留执行权限，可用 `sh install.sh --check standalone`。

## 2. 选一个模式安装

| 命令 | 常驻服务 | 首次使用 |
| --- | --- | --- |
| `./install.sh standalone` | Pi | 打开 Pi 即可 |
| `./install.sh thunder` | Pi、worker、迅雷 | 在本机迅雷面板完成登录 |
| `./install.sh motrix` | Pi、worker、Motrix | 自动配置本地连接 |
| `./install.sh both` | Pi、worker、迅雷、Motrix | 登录迅雷，检查两个下载器状态 |

脚本首次将选定模式写入权限为 `0600` 的 `.env`。已有 `.env` 时直接运行 `./install.sh`，脚本会保留配置。需要提前改端口时，在首次安装前用以下命令创建配置并编辑 `PI_MODE`。保留 `COMPOSE_PROFILES=${PI_MODE}` 这一行，让后续 Docker Compose 命令选用同一组合。

```sh
(umask 077 && set -C && cat .env.example > .env)
```

下载模式会先运行一次无网络的 `init-volumes`，创建目录、设置专用卷的权限，并为 Motrix 准备随机管理令牌。启用 Motrix 时，脚本会先等待它通过健康检查，最长等待 60 秒。超时后仍会启动 Pi 和其余服务，脚本返回非零状态。可用 `docker compose ps` 检查。worker 约每分钟探测一次下载器，机器重启或刚登录迅雷后若暂未就绪，可稍等一分钟并刷新页面。

| 本机地址 | 用途 |
| --- | --- |
| [localhost:8766](http://localhost:8766) | Pi 主界面 |
| [localhost:2345](http://localhost:2345) | 迅雷登录和任务管理，仅对应模式启用 |
| [localhost:8080](http://localhost:8080) | Motrix 管理面板，仅对应模式启用 |

- **迅雷**使用 [cnk3x/xunlei](https://github.com/cnk3x/xunlei) 测试版，首次启动会下载迅雷套件，需要 Linux 的 `SYS_ADMIN` 能力。部分 NAS 安全策略会禁止容器挂载。若无法启动，可先使用 Motrix。不要将迅雷面板转发到公网。
- **Motrix** 使用 [Motrix Server 2.5.2](https://github.com/agalwood/Motrix/blob/v2.5.2/docs/docker-server.zh-CN.md)。Pi 会自动读取专用令牌文件。需要打开管理面板时，可在受信任的本机将 `/data/operator-token` 直接复制到剪贴板，例如 macOS 下运行 `docker compose exec -T motrix cat /data/operator-token | pbcopy`。粘贴登录后清空剪贴板。更改令牌后重新运行 `./install.sh`，更新 worker 的只读副本。
- 两个下载器只发布本机管理端口。worker 只通过 `/ipc/nas.sock` 接受 Pi 的请求，没有对外的 TCP 端口。仅下载有权获取的内容。

## 3. 选择存储位置

默认数据全部保存在本项目的独立命名卷中。Pi 和 worker 使用容器内 UID/GID `10001:10001`。初始化仅调整专用目录的权限，不递归修改已有下载文件。

| 卷 | 内容 |
| --- | --- |
| `pi-data` | Pi 的 `/data`，含数据库、加密密钥和设置 |
| `state` | worker 的 `/state` 任务记录 |
| `media` | worker 的 `/movies`，其中 `incoming/Cue` 接收下载，`ready` 保存符合条件的电影硬链接 |
| `ipc` | 本地 Unix 套接字，Pi 只读挂载 |
| `motrix-data`、`operator` | Motrix 状态及供 worker 读取的令牌副本 |
| `thunder-data`、`thunder-package`、`thunder-downloads` | 迅雷登录数据、套件及独立的默认下载目录 |

迅雷面板里的 `/downloads/Movies/Cue` 和 Motrix 的 `/downloads/Cue` 对应同一个 `media/incoming/Cue`。下载器只能挂载媒体卷中的 `incoming` 子目录。worker 会检查硬链接和原子交接能力，下载目录与 `ready` 必须位于同一文件系统。剧集仅下载。

### 可选，将媒体放在 NAS 指定目录

在首次安装下载模式之前操作。以下示例适用于 Linux 上的本地 Docker Engine。先在 Docker 宿主机创建全新空目录，例如 `/srv/pi-media`，并将下列内容保存为 `compose.override.yaml`。脚本会自动合并它。请将路径换成实际的绝对路径。

```yaml
volumes:
  media:
    name: ${COMPOSE_PROJECT_NAME}_media_local
    driver: local
    driver_opts:
      type: none
      o: bind
      device: /srv/pi-media
```

初始化会把此专用目录的属主设为 `10001:10001`，目录权限设为 `0700`，并写入标记 `.pi-media-v1`。如果目录非空且没有标记，会停止初始化。不要指向已有媒体库、共享根目录或其他下载器正在使用的目录。安装后下载文件位于 `/srv/pi-media/incoming/Cue`，电影交接目录为 `/srv/pi-media/ready`。后续接入媒体整理程序时，可只读取 `ready`。变更卷配置不会自动迁移文件。

## 4. 地址和可选配置

- 默认只绑定 `127.0.0.1`。Pi 的 `NAS_HOST` 必须与浏览器的主机名和端口一致。默认请用 `localhost` 访问。修改 `PI_PORT` 时，示例中的 `NAS_HOST=localhost:${PI_PORT}` 会跟随更新。迅雷和 Motrix 的本机端口可分别用 `THUNDER_PORT` 和 `MOTRIX_PORT` 更改。
- 在另一台电脑使用 NAS 上的 Pi，可先建立 SSH 隧道，例如 `ssh -N -L 8766:127.0.0.1:8766 user@nas`，再从该电脑打开 [localhost:8766](http://localhost:8766)。需要登录迅雷时可额外转发 `2345`。请替换示例用户名和地址。
- `NAS_LAN` 留空允许环回、RFC 1918 私网和 IPv6 ULA。可填写以逗号分隔的私有 CIDR，注意 Docker 端口转发可能改变应用看到的来源地址。此设置不会更改 Docker 端口绑定。
- 远程访问前先在本机设置外网访问密码。仅向受信任的反向代理开放服务端口，下载器面板保持内网访问。设置 `PI_PUBLIC_HOST` 为完整的外网主机名及非标准端口，`PI_PROXY_PEER` 为派实际看到的代理 IP。代理须保留 Host 并覆盖 `X-Forwarded-Proto` 为真实协议，只允许 HTTPS。派会核对代理地址、请求来源、登录状态。
- `PI_PROXY_MODE=cloudflare` 为默认值，要求代理传递真实的 `CF-Ray` 和 `CF-Connecting-IP`。使用 Lucky 终止 TLS 时，改为 `PI_PROXY_MODE=lucky`，例如 `PI_PUBLIC_HOST=pi.example.org:8443`，把此域名单独转发到派的内网 HTTP 地址。不要透传用户提供的代理头。用无痕窗口检查登录页，未登录请求 `/api/nas/tasks` 必须返回 401。
- `TMDB_READ_TOKEN` 可选，用于已确认影片的 TMDB 评分。未配置时仍可读取可用的豆瓣、IMDb 信息。妥善保管 `.env`，不要分享完整的 Compose 展开结果、令牌、数据库或未脱敏日志。
- 默认镜像为 `sexyfeifan/pi:latest`。需要运行当前检出的源码时，请按下节构建本地镜像。

### 用当前源码构建 Pi

在完整源码目录执行：

```sh
docker build -t pi:local .
```

首次安装按上文示例创建 `.env`，再将 `PI_IMAGE` 设为 `pi:local`，并选择 `PI_MODE`。已有安装直接编辑原 `.env`。运行 `./install.sh --check` 核对组合，然后用 `./install.sh` 启动。使用本地镜像时，更新 Pi 先重新构建该镜像，再运行安装脚本。下面的镜像拉取步骤适用于发布镜像。

## 5. 切换模式和维护

切换前先检查下载任务，在可中断时执行 `docker compose down`。保留原 `.env` 的其他设置，修改 `PI_MODE` 后运行 `./install.sh --check` 和 `./install.sh`。切换模式保留命名卷，停用的下载器不会继续处理任务。

更新镜像时先备份 `.env`、数据库、密钥、下载器状态和媒体卷，再执行 `docker compose pull` 和 `./install.sh`。检查状态可用 `docker compose ps`。卸载容器可用 `docker compose down`。请保留命名卷，附加 `--volumes` 会删除这些卷及其中的数据。

## 可选安装与接入 MovieClaw

Pi 的四种安装组合都可独立使用。选择任意下载器组合后，若希望自动整理电影，请按[安装与接入 MovieClaw](MOVIECLAW.md)安装官方镜像、配置共同的宿主机挂载，并在 MovieClaw 新建指向专用 `ready` 目录的规则。派的交接以电影硬链接为基础，MovieClaw 负责识别、刮削及整理入库。

## MovieClaw 入库核验

这是一项可选的只读接入。通用镜像不携带用户的 MovieClaw 凭据，也不会自行读取媒体库。若已有本地核验程序，给派的网页容器增加一个只读目录挂载，例如在 `compose.override.yaml` 中加入以下设置。

```yaml
services:
  pi:
    volumes:
      - ./status:/run/pi-status:ro
    environment:
      PI_LIBRARY_STATUS_FILE: /run/pi-status/library-status.json
```

在宿主机预先建立 `status` 目录，确保容器运行用户可以读取核验文件。核验程序每次生成新文件后原子替换同目录里的 `library-status.json`。以下示例中的时间为 Unix 秒数，任务编号取自派的任务列表。

```json
{"version":1,"checked_at":1798705800,"jobs":{"example_job_id":"imported"}}
```

- 可用状态为 `imported`、`pending`、`failed`、`partial` 和 `unknown`。文件仅存状态与时间，勿写入片名、路径或凭据。
- 硬链接模式下，从下载器任务及清单定位交接文件，再核对 MovieClaw 对应监听台账与目标库仍在位的文件。仅当同一挂载下的文件设备号、inode 和大小一致，且台账完整时才报告已入库。可使用 [library_status.py](../nasbridge/library_status.py) 提供的 `publication` 与 `classify` 辅助函数。
- 文件不存在时按未配置处理。已配置文件中没有匹配任务或证据不足时为待核对。超过 15 分钟未刷新时标明上次核验结果。核验状态不会触发删除或重新入库。
