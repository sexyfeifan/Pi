<p align="center"><img src="cinebridge/static/icon.svg" width="76" alt="派"></p>
<h1 align="center">派 π</h1>
<p align="center">从下一部想看的电影，到自己的 NAS 片库。</p>

派是一款可以自行部署的中文选片和下载管理工具。打开映屿海报墙，按自己的豆瓣评分找片，也可以随机探索。点海报看简介、演员和评分，再按画质与语言挑选片源。

基于 [Cue](https://github.com/Mukicheung/Cue) 二次开发。可单独运行，无需 115 账号。选择下载组件后，可以在同一页面使用迅雷和 Motrix Server。

[安装指南](docs/INSTALL.md) · [Docker Hub](https://hub.docker.com/r/sexyfeifan/pi) · [来源与许可](NOTICE.md)

## 开始使用

在已装好 Docker 和 Compose 的主机上克隆项目，选择下表中的一条安装命令。

```sh
git clone https://github.com/sexyfeifan/Pi.git
cd Pi
./install.sh standalone
```

| 想安装的服务 | 安装命令 |
| --- | --- |
| 派 | `./install.sh standalone` |
| 派、迅雷和 Motrix | `./install.sh both` |
| 派和迅雷 | `./install.sh thunder` |
| 派和 Motrix | `./install.sh motrix` |

先运行 `./install.sh --check both` 可以只查看组合，不启动服务。默认从安装主机打开 [派](http://localhost:8766)。下载器面板也只监听本机。首次使用迅雷需在[迅雷面板](http://localhost:2345)登录。切换组合和从 NAS 远程访问前，请先读[安装指南](docs/INSTALL.md)。

只想体验海报墙和搜片，也可以直接启动单容器。

```sh
docker run -d --name pi -p 127.0.0.1:8766:8766 -v pi-data:/data sexyfeifan/pi:1.0.0
```

## 找一部想看的电影

- **海报墙**每批最多 48 部。选择电影或剧集，再按地区、年份和类型筛选。智能推荐根据已看记录和星级偏好排序，随机探索会混入不同风格的作品。
- **我的评分**支持读取公开可见的豆瓣已看，也可以导入自己的 CSV 或 JSON。个人记录保存在部署端。公开记录可能不完整。
- **影片详情**展示海报、简介、导演、演员和可用的豆瓣、IMDb、TMDB 评分。IMDb 评分经 Cinemeta 获取。要显示 TMDB 分数，请在本地 `.env` 配置 `TMDB_READ_TOKEN`。查不到或无法确认是同一部影片时显示“暂无”。
- **平台热榜**可在八个平台之间切换，保留上次可用片单并显示时间。六个平台可尝试匿名更新。公开镜像中的 Disney+ 和 HBO Max 默认使用随版本提供的片单快照。配置同一个 `TMDB_READ_TOKEN` 后，也可按美国区可看内容的 TMDB 热门排序更新这两个平台。数据源的访问限制会影响时效。海报缓存上限 96 MiB，保留最多 30 天。

## 选择片源与下载器

在搜索结果中展开「片源偏好」。默认显示 4K 和 1080P，可以勾选 720P 和多种语言、音轨或字幕标签。标签由片源名称推断，无法保证实际音轨。多选语言时符合其中一项即可。偏好保存在当前浏览器，可以恢复默认或临时查看全部。

双下载器组合默认优先迅雷，确认未接单时才尝试 Motrix。手动换源时可独立选择下载器。任务面板展示速度、进度和下载器报告的做种人数，缺失数据会标为未知。

### 自动换源

1. 在本次搜索中明确勾选自动换源，再新建下载。旧任务和手动暂停的任务不会被接管。
2. 提交时从搜索结果中预选最多 3 个不同来源。核对标题、年份、季集、画质及语言偏好。没有勾选语言时要求候选与原片源的已知语言标签相同。身份或语言不明时跳过。
3. 下载中连续 10 分钟速度为零且字节数没有增长，后台再检查一次。确认原任务暂停后，用同一下载器和独立目录重新下载。旧文件保留，进度不能跨源继承，需预留空间。
4. 候选用尽、无法确认暂停或提交结果不明确时，停止自动尝试并在任务面板提醒。页面开启且允许系统通知时也可收到浏览器提醒。服务器重启后会重新观察 10 分钟。

### 本地入库

两个下载器共用独立的 `incoming/Cue` 目录。后台在同一文件系统上将符合条件的已完成电影硬链接到 `ready`，剧集仅下载。可把 `ready` 交给 MovieClaw 等媒体管理工具监控。新安装不会自动添加或更改其他软件的媒体库、监控规则或下载目录。

「停止并删除」需要预览并确认文件范围。只对可验证归属的任务开放。已入库的独立硬链接需要在媒体库中单独管理。

## 开发与验证

前端是原生 HTML、CSS 和 JavaScript。运行服务无需 Node.js。Python 3.13 用于构建镜像，Node.js 仅供界面测试使用。

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock 'pytest>=8,<10' 'httpx2>=2'
.venv/bin/pytest -q
npm install --ignore-scripts
npm test
docker build -t pi:local .
```

网页与下载工作进程通过 Unix 套接字通信。请勿公开下载器管理端口、套接字、配置文件或数据卷。只管理自己有权使用的内容。搜索、影片资料和海报依赖外部服务，查询时会向相应服务发送片名或条目标识。
