# forge-agent — Forge 的分身 agent

大脑（本机 Forge）与分身（部署在各目标机上的常驻 agent）之间的协议与实现。

## 设计

- **大脑**：Forge 本体，住在本机，负责思考、决策、派活。
- **分身**：`agent.py`，单文件、只用 Python 标准库，部署在目标机的
  `~/.forge-agent/agent.py`，由用户级 LaunchAgent（macOS）/ systemd --user
  （Linux）常驻，监听 **8799** 端口。
- **bootstrap 只用一次 SSH**：首次把 `agent.py` 放上去、生成 token、拉起
  服务。之后大脑与分身**只走 HTTP API**，不再每次 SSH 登录。
- **技能即文件夹**：Forge 的技能是「SKILL.md + 脚本」的文件夹。大脑通过
  `/skills/push` 把技能目录整包推到分身的 `~/.forge-agent/skills/<name>/`，
  再用 `/skills/run` 在那边执行脚本、回传结果——分身由此获得大脑的全部
  技能，而不需要在目标机上预装任何东西。

## 协议

| 方法 | 端点 | 说明 |
|---|---|---|
| GET | `/health` | 免鉴权探活，返回 `{ok, agent, version}` |
| GET | `/sysinfo` | hostname / OS / 芯片 / CPU 核数 / 内存 / 磁盘 |
| POST | `/exec` `{cmd, timeout}` | 跑 shell 命令，回 `{stdout, stderr, exit}` |
| POST | `/file/read` `{path}` | 回 `{content_b64, size}` |
| POST | `/file/write` `{path, content_b64}` | 写文件（自动建父目录） |
| GET | `/skills` | 列出已部署技能名 |
| POST | `/skills/push` `{name, files:{relpath: content_b64}}` | 推技能整包 |
| POST | `/skills/run` `{name, script, args, timeout}` | 在技能目录内跑脚本（.py 用当前 python，.sh 用 bash），回 `{stdout, stderr, exit}` |

除 `/health` 外全部端点要求 `Authorization: Bearer <token>`。

## 安全模型

- token：每台分身一把，随机 32 字节（hex 64 字符），只存在两端 600 权限
  文件里——分身侧 `~/.forge-agent/token`，大脑侧
  `~/.config/forge-agent/hosts.json`。不硬编码、不进 git、不进日志正文。
- 网络面：agent 绑定 `0.0.0.0:8799`，**设计前提是只经 Tailscale 网络
  到达**（tailnet 成员身份 + token 双层）。不要把 8799 暴露到公网/LAN
  直连环境；要跨公网时先套 tailscale 或反向隧道。
- 能力边界：拿到 token 就等于拿到该机当前用户的 shell——token 即钥匙，
  按钥匙保管。agent 本身不做命令白名单，审计靠 `~/.forge-agent/agent.log`
  （记录每次 exec / file write / skill push+run）。

## 给新机器装分身（bootstrap 清单）

1. SSH 进目标机（此后不再需要）：`mkdir -p ~/.forge-agent/skills`
2. 放 `agent.py` 到 `~/.forge-agent/agent.py`
3. 生成 token：`python3 -c "import secrets;print(secrets.token_hex(32))" > ~/.forge-agent/token && chmod 600 ~/.forge-agent/token`
4. macOS 写 `~/Library/LaunchAgents/ai.forge.agent.plist`
   （ProgramArguments = `/usr/bin/python3 ~/.forge-agent/agent.py`，
   RunAtLoad + KeepAlive），`launchctl bootstrap gui/$UID <plist>`
5. 把该机的 `base_url` + token 记入大脑侧 `~/.config/forge-agent/hosts.json`
   （600 权限），别名如 `mac`
6. 验证：`forge-agent <别名> sysinfo`、`forge-agent <别名> exec 'echo ok'`

## 大脑侧用法

```
forge-agent mac sysinfo
forge-agent mac exec 'ls ~'
forge-agent mac skills
forge-agent mac push hello ~/workspace/forge-agent/test-skills/hello
forge-agent mac run hello hello.py
forge-agent mac read ~/.forge-agent/agent.log
```

大脑在本沙箱里访问 tailnet 地址（100.x）走运行时 Tailscale CONNECT
代理（`${HTTPS_PROXY%:*}:3130`），client.py 已内置该逻辑。
