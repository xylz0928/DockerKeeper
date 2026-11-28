<div align="center">

# DockerKeeper

**自托管多节点 Docker 备份面板** — 增量拉取 · 本地打包 · 变更才传输 · 完整性自愈

[![version](https://img.shields.io/badge/version-1.9.4-blue?style=flat-square)](https://github.com/xylz0928/DockerKeeper)
[![license](https://img.shields.io/badge/license--Apache%202.0-green?style=flat-square)](LICENSE)

**简体中文** | [English](README.en.md)

</div>

---

## 🎯 适合谁

**DockerKeeper 面向自建 Docker 的个人与小团队**——如果你符合下面任意一条，这就是为你做的：

- 家里/工作室跑着 **1~N 台 Docker 主机**（All-in-One 小主机、旁路由 NUC、几只云小鸡），栈越攒越多，数据散在各处；
- 备份还停留在**散装 shell 脚本**或"想起来才 tar 一下"，没有统一入口；
- 目的地是 **NAS / SMB / NFS / rsync / SSH** 任一形态，希望"变更才传输"，别把链路和磁盘浪费在没变的数据上；
- 想要**昨晚到底备没备成**有一目了然的答案，出事时能第一时间收到邮件/钉钉。

> 不适合：企业级持续数据保护（CDP/秒级快照/异地灾备编排）——那是存储厂商的活；本工具专注**个人与小团队的、可审计的容器数据备份**。

## 🤔 解决什么问题

对着上面的人群，四个高频痛点：

1. **脚本散、改一漏三**——卷、宿主目录、compose、数据库四种形态各一套脚本，没有统一的备份面；
2. **断了没人知道**——传了一半的文件躺在目的地，下次还被当成"已备份"，恢复时才发现是坏的；
3. **成没成没人答**——哪个源失败、哪轮没跑，全靠翻箱倒柜；直到恢复日才开始紧张；
4. **目的地只进不出**——过期存档永不清理，磁盘悄悄被塞满。

DockerKeeper 把这四条收敛为**一条流水线 + 一块面板**：多主机统一接入、没变化就不传输、断档靠"发运记录对账"自愈、执行结果三色可读、异常退出日志可查、失败直接推到你手机。

## ✨ 主要功能

**省心的传输**——`源 → 增量拉取到本地 mirror → 打包 → 仅变更任务推往目的地`；每次成功发运记录 `{签名, 文件名, 字节数}`，跳过前与远端**按字节数对账**，半截/损坏文件下一轮自动补传；保留策略按天数真清理、**每目录最新一份永不删**。

**全形态接入**——源：SSH(真增量) / Docker Socket / Portainer；任务：卷(含匿名) · 宿主目录 · compose(原生yml) · 数据库dump(原生sql，三大引擎自动探测)；目的地：本地 · CIFS/NFS挂载 · 纯SSH管道 · rsync 两通道。

**计划与状态**——cron 预设(每15分→每月)定时执行；状态灯逐级汇总到栈/容器/**源胶囊**。

**看得见的执行**——总进度+子阶段(拉取/导出/打包/传输的字节·百分比·速度)跨浏览器可见；**结构化日志**（code+参数落盘，随界面语言渲染，模块名中英兼容）多维筛选自动刷新；**发起行/收尾行对账**，跑到一半被杀一眼识别；手动终止保留已完成进度并标注未执行数量；历史存档按任务列出文件与大小。

**通知到人**——邮件或钉钉单通道、env 优先灰显锁定；**通知语言独立于页面语言**（`NOTIFY_LANG`，未设默认英语，设置后界面胶囊锁定）；推送保持简要（概览+失败原因，✅/♻️/🟡/❌ 图标表意，详情看网页），完整报告含每条任务结果、超长自动截断；手动终止同样发通知。

## 🖼 显示效果

**备份源**

<img src="https://raw.githubusercontent.com/xylz0928/ReadmeContents/main/DockerKeeper/DockerKeeper_Sources_CN.png" width="100%" alt="备份源">

**容器**

<img src="https://raw.githubusercontent.com/xylz0928/ReadmeContents/main/DockerKeeper/DockerKeeper_Containers_CN.png" width="100%" alt="容器">

**计划**

<img src="https://raw.githubusercontent.com/xylz0928/ReadmeContents/main/DockerKeeper/DockerKeeper_Plans_CN.png" width="100%" alt="计划">

---
## 🚀 快速开始

```bash
# 1) 拉取发布镜像（由本仓库 GitHub Actions 自动构建产出，无需本地构建）
docker pull ghcr.io/xylz0928/dockerkeeper:1.9.4

# 2) 用下方【最简可运行示例】启动
docker compose up -d
```

> **可选：托管到 Portainer** —— `./scripts/portainer-deploy.sh`（需要 `PORTAINER_URL` / `PORTAINER_TOKEN`）。升级时它读取你在 Portainer 上的当前栈文件**原样透传**，只更新镜像版本号，绝不覆盖你的修改。

### 📄 最简可运行示例

复制即用：

```yaml
services:
  dockerkeeper:
    image: ghcr.io/xylz0928/dockerkeeper:1.9.4   # 换成你要用的版本号
    container_name: dockerkeeper
    restart: unless-stopped
    expose:
      - "8080"                                   # 不发布端口，由反向代理转发
    environment:
      TZ: Asia/Shanghai
    volumes:
      - dockerkeeper-config:/data                # 配置、加密凭据、日志、主密钥
      - dockerkeeper-mirror:/opt/mirror          # 引擎拉取的解包镜像（增量比对用）
      - /root/.ssh:/root/.ssh:ro                 # 用 SSH 源/目的地时需要
    networks:
      - webs

volumes:
  dockerkeeper-config:
  dockerkeeper-mirror:

networks:
  webs:
    external: true    # 先执行: docker network create webs（给反代用；不用反代可删掉 networks 两段，走默认网络）
```

### ⚙️ 高级参数说明（按需开启）

| 参数 | 说明 |
|------|------|
| `image: ...:${DK_IMAGE_TAG}` | 部署脚本模式：tag 由 `VERSION` 注入，版本变化即触发重建（直接写死版本号则每次手动改） |
| `ports:`（注释态） | 默认不对外发布；临时调试取消注释，用 `宿主IP:8099` 直连 |
| `- /var/run/docker.sock:...` | 启用"本机 Docker Socket 源"节点才需要；不用可删，安全面更小 |
| `cap_add: SYS_ADMIN / DAC_READ_SEARCH` | 仅 `local_mount`（CIFS/NFS 挂载目的地）需要；纯 rsync/本地路径部署整段删除 |
| `security_opt: apparmor=unconfined` | 容器内挂载需放行；同上，非 local_mount 场景建议删除 |
| `SECRET_KEY` | 不填则自动生成 `/data/.master.key`；备份 config 卷时请单独保管该文件 |
| 固定 `ipv4_address` | 反代按域名"解析一次缓存"时有用（容器重建换IP会502）；按需在 `networks.webs` 下自行添加 |
| mirror 卷挂大盘 | `volumes.dockerkeeper-mirror` 下展开 `driver: local + driver_opts(bind到已挂载目录)`，注意 `device` 必须预先存在 |
| 通知环境变量 | 见下节表格；env 优先于界面设置，对应字段自动灰显 |

## 🔔 通知环境变量（可选，系统内设置为兜底）

| 变量 | 说明 |
|------|------|
| `NOTIFY_CHANNEL` | `email` / `dingtalk`；不写则按"有邮件参数=邮件"自动裁决（双设邮件优先） |
| `NOTIFY_MODE` | `fail_only`（默认）/ `always` |
| `NOTIFY_LANG` | 通知语言 `zh-CN` / `en-US`（未设默认英语）；设置后通知页胶囊锁定为生效项 |
| `NOTIFY_EMAIL_HOST/PORT/USER/PASSWORD/FROM/TO/SSL` | SMTP 配置；`NOTIFY_EMAIL_PASSWORD` 不回传前端 |
| `NOTIFY_DINGTALK_WEBHOOK/SECRET` | 群机器人 Webhook 与加签密钥（签名=标准 Base64 + 全 URL 编码） |

> env 优先：对应字段在界面上显示 env 值并灰显锁定；钉钉限 20 条/分钟（超限限流10分钟），本工具单轮仅发一条。

## 📐 架构与行为说明（FAQ）

- **恢复是手动流程**（本工具专注备份）：`tar -xzf` 回原位 / rsync 回源路径，compose 用 `docker compose up -d` 重放，dump 直接导入数据库。
- **定时错过的窗口不补跑**：进程不在即跳过，重启后等待下一周期（发起/收尾日志可对账）。
- **SSH host key 变更**（如 NAS 重装）会导致连接失败：清空 `/data/known_hosts` 对应条目重试。
- **纯 SSH 通道下"打包"与"传输"合并显示**：管道一体、无中间产物；rsync 通道则分两段各自精确显示。
- **勿把 DockerKeeper 自身 config 卷选入备份**：其内含加密凭据且 master key 同卷，异地恢复无法解密（界面保存时会告警）。
- **密钥管理**：所有密码/密钥加密存于 `/data`，界面只回传"是否已配置"标记。

## 🤝 欢迎共创

DockerKeeper 还在快速演进期，**非常欢迎你参与进来**：

- 🐛 **报 Bug**：提 [Issue](https://github.com/xylz0928/DockerKeeper/issues) 时尽量附上部署环境（源/目的地类型、版本号）与相关日志页截图，能省掉一半来回；
- 💡 **提想法**：新源类型、新目的地、通知渠道、界面改进——觉得缺什么就开个 Issue 讨论；
- 🔀 **提 PR**：提交前请先开 Issue 对齐方案；代码、文档、中英翻译、示例 compose 都欢迎；
- 🌟 **点个 Star**：如果它替你省下了备份的心力，一颗星是最大的鼓励。

---

## 🍡赏我一把 Token
**制作不易，感谢支持**
![赞赠](https://raw.githubusercontent.com/zzsj0928/ReadmeContents/master/general/donate-zed.jpg)
