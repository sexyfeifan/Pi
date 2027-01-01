# 可选安装与接入 MovieClaw

派可以独立选片、搜索和管理下载。希望把已下载的电影自动识别、刮削并整理到媒体库时，可单独运行 MovieClaw。派的迅雷、Motrix 或双下载器组合会把符合条件的电影硬链接到专用 `ready` 目录，MovieClaw 通过自己的自动入库规则接收。派的剧集下载保留在下载目录。

## 安装 MovieClaw

已有 MovieClaw 的用户可以使用现有实例，为派添加一个专用目录和入库规则。新安装请使用官方镜像 `movieclaw/movieclaw`，按上游的安装和首次配置文档完成管理员初始化。[MovieClaw 源码与发行版](https://github.com/movieclaw/MovieClaw) · [Docker 安装](https://movieclaw.io/zh/docs/install) · [首次配置](https://movieclaw.io/zh/docs/first-run)

下面是一台 Linux 或 NAS Docker 宿主机上的示例。请使用自己的实际目录，在独立的 MovieClaw 项目目录中创建 `compose.yaml`：

```yaml
services:
  movieclaw:
    image: movieclaw/movieclaw:latest
    init: true
    restart: unless-stopped
    ports:
      - "127.0.0.1:3000:3000"
    environment:
      TZ: Asia/Shanghai
    volumes:
      - ./data:/app/data
      - /srv/media:/media
```

预先建立宿主机的 `/srv/media` 和下文的两个专用子目录，运行 `docker compose up -d`。示例从宿主机浏览器打开 [MovieClaw 本机入口](http://localhost:3000)。已在其他机器上使用的 MovieClaw 实例继续采用它自己的访问地址。

## 给两套服务配置共同存储

在首次安装派的下载模式之前，按[派的指定目录配置](INSTALL.md#可选将媒体放在-nas-指定目录)把派的 `media` 卷指向新的空目录 `/srv/media/pi`。在例子中的 MovieClaw 容器，把共同父目录 `/srv/media` 一次挂载到 `/media`。正式电影目录单独使用 `/srv/media/library/pi-movies`。

| 用途 | Docker 宿主机路径 | 对应容器的目录 |
| --- | --- | --- |
| 派的下载目录 | `/srv/media/pi/incoming/Cue` | 派 worker 的 `/movies/incoming/Cue` |
| 已经核对的电影交接目录 | `/srv/media/pi/ready` | 派 worker 的 `/movies/ready`，MovieClaw 的 `/media/pi/ready` |
| 正式电影库 | `/srv/media/library/pi-movies` | MovieClaw 的 `/media/library/pi-movies` |

硬链接要求下载目录和交接目录在同一文件系统上。MovieClaw 的硬链接入库也要求交接目录和正式库位于同一文件系统，并且在 MovieClaw 内处于同一个挂载下。对于跨主机的 SMB 或 NFS 部署，先核实共享存储的硬链接、访问权限及文件事件行为。[官方安装文档的网络挂载说明](https://movieclaw.io/zh/docs/install)

派和 worker 使用容器内 UID/GID `10001:10001`。初始化会调整派的专用目录权限，故请使用新的空子目录。MovieClaw 的运行身份也应能读取交接目录、写入正式库，并按入库方式拥有所需权限。请在容器内检查实际访问权限，特别是启用了用户命名空间或 NAS ACL 时。

## 新建正式电影库与自动入库规则

1. 在 MovieClaw 的「媒体库 → 添加媒体库」新建电影库，例如「派电影」，根路径填容器内的 `/media/library/pi-movies`。
2. 在「设置 → 自动入库」新建一条规则，源目录填 `/media/pi/ready`，目标选「派电影」，入库方式选「硬链接」。 `ready` 在这里是规则的源目录。已经初始化的派目录可通过跳过存量选项让规则只处理之后到达的文件。
3. 用一个有权下载的小样片验收。派先显示文件已交接，再在 MovieClaw 查看该条规则的处理记录及「派电影」库的在位文件。根据识别结果核对片名、年份和整理路径。[MovieClaw 自动入库说明](https://movieclaw.io/zh/docs/first-run)

如果 MovieClaw 看不到 `ready`，先核对派卷的宿主机路径和 MovieClaw 容器内的路径。出现跨盘、挂载或权限错误时，先检查交接目录和正式库是否位于同一个挂载下。

## 可选，把已核实的入库状态显示在派

通用版的安装路径以目录交接和 MovieClaw 自己的规则为基础。派可以读取宿主机核验程序生成的状态快照，用硬链接身份和 MovieClaw 台账确认目标库文件在位，再显示「已入库」。这项接入需要自行提供核验程序，通用镜像提供状态读取和比对辅助函数。未接入时，可从 MovieClaw 查看实际入库结果。[状态文件格式与只读挂载](INSTALL.md#movieclaw-入库核验)
