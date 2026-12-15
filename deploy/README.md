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
Caddy (TLS 终结, /etc/caddy/Caddyfile)
   │  reverse_proxy
   ▼
uvicorn (systemd: agent-bug-mvp)  →  /opt/agent-bug-mvp
```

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

代码更新：本地改 `main.py` 后重新上传并重启服务即可（单文件应用，无需重启 nginx/caddy）：

```bash
tar czf - main.py | ssh -p 16822 root@192.255.248.9 "tar xzf - -C /opt/agent-bug-mvp && systemctl restart agent-bug-mvp"
```

## 验证

`tests/smoke_test.py` 已对生产地址完整通过（2026-12-15，10 项断言）：

```bash
.venv/Scripts/python tests/smoke_test.py \
  --base https://bug.161808.xyz \
  --dev-key <DEV_KEY> --agent-key <AGT_KEY>
```

注意：国内网络环境下高位端口（如直连 :8000）不可达，请一律走 https://bug.161808.xyz（443）。
