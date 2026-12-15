# 服务器部署记录（RackNerd VPS）

- 服务器：192.255.248.9（SSH 端口 16822，密钥见仓库外 `../ssh/`，**密钥不入库**）
- 访问地址：**https://bug.161808.xyz**（Let's Encrypt 自动签发/续期，由 Caddy 管理）

## 架构

```
用户/Agent
   │ https (443)
   ▼
nginx (SNI 流式分流, /etc/nginx/stream-enabled/443-sni.conf)
   │  bug.161808.xyz → 127.0.0.1:8444 (proxy_protocol 透传)
   ▼
Caddy (TLS 终结 + 看板门禁, /etc/caddy/Caddyfile)
   │  Basic Auth 仅匹配 path /（看板页面）；/api 与 /uploads 直通
   ▼
uvicorn (systemd: agent-bug-mvp，仅监听 127.0.0.1:8000)  →  /opt/agent-bug-mvp
```

**防护分层**：
1. **看板门禁**（Caddy `basic_auth /`，用户 `bugadmin`）：仅保护浏览器打开的看板页面 `/`，
   公网扫描器打不开界面；Agent 与 API 调用**不使用**此凭据（口令不进任何提示词）。
   口令只存用户处与看板「看板门禁」面板，Caddyfile 中仅存 bcrypt 哈希。
   更换口令：`caddy hash-password --plaintext '<新口令>'` 生成哈希，替换 Caddyfile 中哈希后
   `systemctl reload caddy`，再到看板「看板门禁」面板同步保存新口令。
2. **API 鉴权**：全部接口由 `X-API-Key` 保护（144 位熵、developer/agent 角色隔离）；
   仅 `/api/agent-guide` 免 Key（只含项目名与目标地址，属公开引导信息）。
3. **后端不对公网开放**：uvicorn 仅绑 `127.0.0.1:8000`，ufw 已关闭 8000 端口，Caddy 是唯一入口。

同机还跑有 www.161808.xyz 静态站（同走 8444）、18080 的 hub 服务、4443 的默认后端，互不影响。

## 关键文件（服务器端）

| 文件 | 作用 |
| --- | --- |
| `/opt/agent-bug-mvp/` | 代码 + `.venv` + `bug_mvp.db`（SQLite，WAL 模式） |
| `/etc/systemd/system/agent-bug-mvp.service` | 常驻服务：`uvicorn main:app --host 0.0.0.0 --port 8000`，开机自启、崩溃 3 秒重启 |
| `/etc/nginx/stream-enabled/443-sni.conf` | SNI 分流表：`bug.161808.xyz → 127.0.0.1:8444` |
| `/etc/caddy/Caddyfile` | 站点块：`https://bug.161808.xyz:8444 → reverse_proxy 127.0.0.1:8000` |

本目录 `443-sni.conf` 与 `Caddyfile.bug-site.conf` 为上述两处改动的留档（2026-12-15 部署时版本）。
改动时原文件已在服务器端备份（`.bak-202612150256`）。

## 常用运维命令（SSH 到 VPS 后）

```bash
systemctl status agent-bug-mvp          # 服务状态
journalctl -u agent-bug-mvp -n 100      # 查看日志（初始 API Keys 也在里面）
systemctl restart agent-bug-mvp         # 重启
```

### 数据安全红线

- 清理冒烟残留**只用** `deploy/cleanup_smoke.py`（fingerprint 前缀精确匹配），
  **严禁** `DELETE FROM bugs` 这类无差别清表——曾误删 Muse 真实数据。
- 应急恢复工具：`deploy/forensic_wal_scan.py`（从主库 + WAL 历史页版本打捞被删行）。
- 事故快照存于服务器 `/root/dbrescue/`（2026-12-15 事故当日留存）。

代码更新：本地改 `main.py` 后重新上传并重启服务即可（单文件应用，无需重启 nginx/caddy）：

```bash
tar czf - main.py | ssh -p 16822 root@192.255.248.9 "tar xzf - -C /opt/agent-bug-mvp && systemctl restart agent-bug-mvp"
```

## 验证

`tests/smoke_test.py` 已对生产地址完整通过（2026-12-15，10 项断言）：

```bash
.venv/Scripts/python tests/smoke_test.py \
  --base https://bug.161808.xyz \
  --dev-key <DEV_KEY> --agent-key <AGT_KEY> \
  --basic-auth "bugadmin:<口令>"
```

注意：服务只经 https://bug.161808.xyz（443，Basic Auth + HTTPS）暴露；直连 8000 已被关闭
（ufw 删除放行 + 后端仅回环监听），任何绕过门禁的路径都不存在。
