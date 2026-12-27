# AI 额度（ai-quota）

一个 Linux Mint / Cinnamon 的桌面 Desklet：显示 **OpenCode Go** 的限额窗口（5 小时 / 每周 / 每月）还剩多少，以及 **DeepSeek** API 账户余额。

- 直接复用本机 OpenCode（或 pi）已经登录的凭据，不用重新填 key、不刷新 token、不写任何登录文件。
- 卡片本身不联网、看不到 key；只有后台的 Python 采集器访问两个官方用量接口。
- 每个 AI 服务是独立的一层圆角分区，边界清晰；点击分区标题栏可以**折叠 / 展开**，折叠后只保留一行摘要（省空间，订阅多了也不会占满屏幕），折叠状态会被记住。
- 倒计时每秒在本地更新；数据过期、登录失效、网络失败都会明确标出，绝不把失败显示成 0。
- 第一版只做最小可用集：OpenCode Go + DeepSeek 余额。

在 Linux Mint 27（Cinnamon 6.8.7，Wayland 会话）上开发和验证。

## 卡片长什么样

每个 AI 服务是一块独立的圆角分区（比卡片底色略亮、带细边框），标题栏可以点击。展开时：

```
┌──────────────────────────────────────┐
│ AI 额度                更新于 15:01 ↻ │
│ ╭──────────────────────────────────╮ │
│ │ OpenCode Go  [Go]             ▼  │ │
│ │ 5 小时                  剩余 100% │ │
│ │ ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓ │ │
│ │ 2 小时 36 分钟后重置              │ │
│ │ 每周                     剩余 96% │ │
│ │ ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓░░ │ │
│ │ 16 小时 59 分钟后重置             │ │
│ │ 每月                     剩余 83% │ │
│ │ ▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓▓░░░░ │ │
│ │ 15 天 3 小时后重置                │ │
│ ╰──────────────────────────────────╯ │
│ ╭──────────────────────────────────╮ │
│ │ DeepSeek                      ▼  │ │
│ │ ¥12.83    充值 ¥12.83 · 赠金 ¥0.00│ │
│ ╰──────────────────────────────────╯ │
└──────────────────────────────────────┘
```

折叠后只保留标题栏和摘要（`▼` 变成 `▶`）：

```
┌──────────────────────────────────────┐
│ AI 额度                更新于 15:01 ↻ │
│ ╭──────────────────────────────────╮ │
│ │ OpenCode Go  [Go]   最低 83%  ▶  │ │
│ ╰──────────────────────────────────╯ │
│ ╭──────────────────────────────────╮ │
│ │ DeepSeek             ¥12.83  ▶  │ │
│ ╰──────────────────────────────────╯ │
└──────────────────────────────────────┘
```

- 折叠摘要：OpenCode Go 显示最紧的窗口（默认「剩余量」模式显示 `最低 XX%`；「已用量」模式显示 `最高 XX%`），颜色按剩余量分级；DeepSeek 显示余额（多种币种显示前两个，用 ` · ` 连接）。数据过期（stale）时摘要前加 `⚠`；没有数据时显示「无数据」；所有窗口都已过重置时间、等待刷新时显示「已重置」。
- 进度条按剩余量填充；颜色阈值：剩余 `> 50%` 绿色，`20%–50%` 琥珀色，`< 20%` 红色。
- 某个窗口 `status` 不是 `ok` 时显示「已用尽」（红色、空条）。
- 重置时间已过但还没拿到新数据时显示「已重置，等待刷新」，同时自动触发一次刷新。
- 采集失败时保留上一次的好数据、内容变暗，并在下方显示「刷新失败：原因 / 仍显示 HH:MM 的数据」；如果从未成功过，则显示错误与处理提示（例如「未找到登录凭据 / 请先登录 opencode 或 pi」）。
- 用 `poller.py demo` 写入演示数据时标题旁会出现「演示数据」小标签。

## 安装

要求：

- Cinnamon 桌面（在 Cinnamon 6.8.7 上测试；Desklet API 需要 Cinnamon 5.x+）
- `python3`（仅标准库；3.9+ 均可）
- 至少有一个已经登录的 OpenCode 或 pi；或者手动提供 API key（见下文）

```bash
cd ai-quota
./install.sh
```

安装脚本只写用户目录，不需要 root：

1. 把 Desklet 复制到 `~/.local/share/cinnamon/desklets/ai-quota@local/`
2. 把采集器复制到 `~/.local/share/ai-quota/`
3. 立即采集一次，写入 `~/.cache/ai-quota/state.json`
4. 通过 GSettings 把 `ai-quota@local` 加进 `org.cinnamon` 的 `enabled-desklets`，卡片直接出现在桌面（默认位置 `120,100`）

选项：

| 选项 | 说明 |
| --- | --- |
| `--demo` | 首次写入演示数据（不访问真实接口），方便先看界面；点卡片右上角刷新即可切换回真实数据 |
| `--no-enable` | 只复制文件，不自动把 Desklet 放到桌面 |
| `-h`, `--help` | 显示帮助 |

环境变量 `AI_QUOTA_DESKLET_X` / `AI_QUOTA_DESKLET_Y` 可以改自动添加时的位置。如果自动添加失败（比如找不到带 PyGObject 的 Python），手动添加即可：**右键桌面 → 添加 Desklet（桌面小工具）→ 选「AI 额度」**。

更新：重新运行 `./install.sh` 即可（不会移动桌面上已有的卡片）。

卸载：

```bash
./uninstall.sh
```

会从 `enabled-desklets` 里移除、删除 Desklet 与采集器文件以及 `~/.cache/ai-quota`；`~/.config/ai-quota`（如果手动放了 key）会保留。

## 使用

- **刷新**：点右上角 `↻`，或右键卡片 →「立即刷新」。加载卡片时、以及每隔「自动刷新间隔」（默认 5 分钟）会自动刷新。手动刷新有 5 秒防抖；采集器有文件锁，不会并发运行。
- **折叠 / 展开**：点击某个服务的标题栏（分区顶部那一行）即可折叠或展开该服务；箭头 `▼` / `▶` 和右侧摘要会跟着变化。折叠后的摘要含义见上文「卡片长什么样」。折叠状态保存在 `~/.config/ai-quota/ui-state.json`，重启 Cinnamon 或重载 Desklet 后保持。
- **右键菜单**：立即刷新、展开全部、折叠全部，以及 Cinnamon 自带的配置 / 关于 / 移除。
- **配置**：右键卡片 →「配置…」：
  - 自动刷新间隔（30–3600 秒，默认 300）
  - 限流窗口显示：剩余量（默认）/ 已用量（颜色始终反映剩余量；折叠摘要也会相应变成「最高 XX%」）
  - 卡片宽度（280–480 像素，默认 300）
  - 卡片不透明度（0.5–1.0，默认 0.92）
  - 是否在标题栏显示更新时间
- **移动**：直接拖动卡片（Cinnamon 会记住位置）；卡片标题栏、分区标题栏以外的空白区域都可以拖。

命令行工具（在 `~/.local/share/ai-quota/poller.py`）：

```bash
python3 ~/.local/share/ai-quota/poller.py status   # 打印当前快照
python3 ~/.local/share/ai-quota/poller.py run      # 立即采集一次
python3 ~/.local/share/ai-quota/poller.py demo     # 写入演示数据（会覆盖当前 state.json）
```

> 注意：`demo` 会覆盖 `~/.cache/ai-quota/state.json`，卡片随即显示「演示数据」。点一下卡片右上角刷新（或运行 `poller.py run`）即可恢复真实数据。

## 数据来源与凭据

| 服务 | 接口 | 显示内容 |
| --- | --- | --- |
| OpenCode Go | `GET https://opencode.ai/zen/go/v1/usage`（`Authorization: Bearer <key>`） | `usage.rolling`（5 小时）、`weekly`（每周）、`monthly`（每月）的已用百分比、状态、重置时间 |
| DeepSeek | `GET https://api.deepseek.com/user/balance`（`Authorization: Bearer <key>`） | `balance_infos[]` 中的币种、总余额、充值余额、赠金余额，以及 `is_available` |

两个接口都没有公开文档，属于服务方控制台自己使用的接口，随时可能变化或限流。

### 凭据解析顺序

每个服务独立按以下顺序查找**静态 API key**（找到即停）：

1. 环境变量：`OPENCODE_API_KEY`（或 `OPENCODE_GO_API_KEY`）、`DEEPSEEK_API_KEY`
2. 可选配置文件 `~/.config/ai-quota/config.json`：

   ```json
   {
     "opencode_api_key": "……",
     "deepseek_api_key": "……"
   }
   ```

3. OpenCode（v2.x）凭据库 `~/.local/share/opencode/opencode.db` 的 `credential` 表：`active = 1`、`integration_id` 为 `opencode`（或 `opencode-go`）/ `deepseek`，取最近更新的记录，解析 `value` JSON 里的 `key`
4. 旧版 OpenCode 的 `~/.local/share/opencode/auth.json`（`opencode` / `opencode-go`、`deepseek` 条目）
5. pi 的 `~/.pi/agent/auth.json`（`opencode-go`、`deepseek` 条目）

说明：

- OpenCode 数据库以 SQLite **只读模式**（`mode=ro`）打开，不会修改它，也不影响正在运行的 OpenCode。
- 只读取静态 API key；OAuth 条目（没有 `key` 字段）会被忽略，本工具不做 token 刷新。
- 想临时覆盖来源，用环境变量即可；想永久指定，用 `config.json`。
- 路径相关的可选环境变量（排查/测试用）：`AI_QUOTA_CACHE_DIR`、`AI_QUOTA_CONFIG_DIR`、`AI_QUOTA_OPENCODE_DB`、`AI_QUOTA_OPENCODE_AUTH`、`AI_QUOTA_PI_AUTH`；XDG 变量（`XDG_CACHE_HOME`、`XDG_CONFIG_HOME`、`XDG_DATA_HOME`）照常生效。

## 状态文件

采集器把快照写到 `~/.cache/ai-quota/state.json`（目录 `0700`、文件 `0600`，先写临时文件再原子替换）。**里面只有数字、时间戳和错误类别，没有 key、邮箱、请求头或原始响应。**

完整示例见 [`fixtures/state-demo.json`](fixtures/state-demo.json)（与 `poller.py demo` 生成的结构一致）。结构（schema 1）：

```jsonc
{
  "schema": 1,
  "updated_at": 1800007200000,          // 本次采集尝试的时间（Unix 毫秒）
  "demo": true,                         // 仅演示数据有；真实快照没有这个字段
  "providers": {
    "opencode_go": {
      "id": "opencode_go", "label": "OpenCode Go",
      "status": "ok",                   // ok | stale（刷新失败但保留了旧数据）| error（从未成功）
      "fetched_at": 1800007200000,      // 最近一次尝试
      "last_success_at": 1800007200000, // 最近一次成功；error 时为 null
      "error": null, "error_code": null,
      "credential_source": "opencode-db", // env | config | opencode-db | opencode-auth | pi-auth
      "plan": "Go",
      "windows": [
        {
          "id": "rolling", "label": "5 小时",
          "used_percent": 12, "remaining_percent": 88,
          "status": "ok",               // 接口原始 status；非 ok 时剩余按 0 处理
          "resets_at": 1800016920000    // Unix 毫秒；未知时为 null
        }
      ]
    },
    "deepseek": {
      "id": "deepseek", "label": "DeepSeek",
      "status": "ok", "fetched_at": 1800007200000, "last_success_at": 1800007200000,
      "error": null, "error_code": null, "credential_source": "opencode-db",
      "is_available": true,
      "balances": [
        { "currency": "CNY", "total": "12.83", "granted": "0.00", "topped_up": "12.83" }
      ]
    }
  }
}
```

错误分类（`error_code` → 界面显示的 `error`）：

| `error_code` | 含义 | 界面提示 |
| --- | --- | --- |
| `no_auth` | 没有找到凭据 | 请先登录 opencode 或 pi |
| `auth` | HTTP 401/403 | 登录可能已过期，请重新登录 |
| `rate_limit` | HTTP 429 | 请求过于频繁，请稍后再试 |
| `network` | 连接失败/超时 | 请检查网络后重试 |
| `http` | 其他 HTTP 错误 | 服务暂时不可用，请稍后重试 |
| `bad_response` | 响应不是预期结构 | 服务返回了无法识别的内容 |
| `internal` | 未预料异常 | 请稍后点刷新重试 |

## 工作原理

```
~/.local/share/opencode/opencode.db   （只读）
~/.local/share/opencode/auth.json     （只读，旧版）
~/.pi/agent/auth.json                 （只读）
环境变量 / ~/.config/ai-quota/config.json
                  │
                  ▼
        poller.py（Python 3 标准库，单次运行）
          · 文件锁，避免并发
          · 每个接口 15 秒超时、最多 256 KB 响应
          · 失败时保留上次好数据并标记 stale
          · 原子写入 state.json
                  │
                  ▼
   ~/.cache/ai-quota/state.json（0600，无密钥）
                  │
                  ▼
Desklet（GJS / St / Cairo）
  · 每秒 tick：倒计时、检查 state.json 是否变化
  · 到刷新间隔或点击刷新时，异步启动 poller.py（不阻塞 Cinnamon）
  · 只在内存中绘制，不发起网络请求、不读取任何凭据
```

- **为什么把采集器拆出来**：网络慢或接口挂掉不会卡住 Cinnamon；密钥只出现在采集器进程里；卡片只是纯渲染。
- **为什么没有 systemd 服务**：卡片按需启动一次性的采集器即可，不额外增加常驻服务；关掉卡片后也不会在后台轮询。
- **重置跨过时**：倒计时归零时卡片先切换为「已重置」，并在 15 秒后（且距上次尝试足够久）自动刷新一次。
- **演示数据不会自动被覆盖**：当快照带 `demo: true` 时，自动轮询会暂停，只有手动刷新才切回真实数据。
- **分区与折叠**：每个服务由 `_addProviderHeader` 画出可点击的标题栏和圆角分区；折叠状态只保存在 Desklet 自己的 `~/.config/ai-quota/ui-state.json`（`{"version": 1, "collapsed": {"deepseek": true}}` 这种形式，只有布尔值）。采集器不读写这个文件。点击标题栏会重画卡片正文；`state.json` 变化时保留当前折叠状态。

## 排查

```bash
python3 ~/.local/share/ai-quota/poller.py status   # 看当前状态 / 错误
python3 ~/.local/share/ai-quota/poller.py run      # 手动跑一次，看输出
opencode auth list                                 # 确认 OpenCode 已登录
```

- 卡片显示「尚未安装采集器」：没跑过 `install.sh`，或 `~/.local/share/ai-quota/poller.py` 被删了。
- 「未找到登录凭据」：先用 `opencode auth login`（或 `pi` 登录）登录，或设置 `OPENCODE_API_KEY` / `DEEPSEEK_API_KEY`，然后点刷新。
- 「登录已失效（HTTP 401/403）」：key 过期/被撤销，重新登录或换 key。
- 看 Cinnamon 的 JS 报错：`~/.xsession-errors`（搜索 `ai-quota`）。
- 卡片找不到：右键桌面 → 添加 Desklet，或者查看 `gsettings get org.cinnamon enabled-desklets` 里是否有 `ai-quota@local:...`。

## 已知限制

- 两个用量接口、以及 OpenCode 的凭据库结构（v2.6.7 的 `credential` 表）都是非公开契约，升级后可能失效。失效时采集器会自动回退到旧的 `auth.json`、pi 登录、环境变量或 `config.json`。
- 只跟踪 OpenCode Go 和 DeepSeek 余额；OpenCode Zen（按量）、Claude、Codex、Gemini 等没有包含。
- DeepSeek 返回的是账户余额（充值 + 赠金），没有「百分比配额」的概念。
- 卡片位于桌面层，会被窗口遮挡；这是 Cinnamon Desklet 的正常行为。
- 面向 Cinnamon；其他桌面环境无法使用这个 Desklet（但 `poller.py` 和它的状态文件可以单独使用）。
- 卡片宽度、窗口数量不随内容自适应换行；在最小宽度 280px 下，当前文案（含最长的日期时间、演示标签与折叠摘要如「⚠ 最高 100%」）可以放下。
- 默认全部展开；服务多了以后可以折叠不常看的服务，折叠状态按服务 id 记住（重启/重载后保持）。

## 目录结构

```
ai-quota/
├── desklet/ai-quota@local/
│   ├── metadata.json          # Desklet 元数据
│   ├── settings-schema.json   # 配置项
│   ├── stylesheet.css         # 卡片样式（分区、标题栏、摘要、箭头）
│   └── desklet.js             # 界面、折叠状态、倒计时、刷新调度
├── poller/
│   ├── poller.py              # 采集主流程、合并、原子写、CLI
│   └── providers.py           # 凭据解析、两个接口的请求与解析
├── fixtures/state-demo.json   # 状态文件示例
├── tests/
│   ├── test_providers.py      # 凭据解析、响应解析、HTTP 错误映射
│   └── test_poller.py         # 状态合并、stale/error、权限、锁、CLI、格式化
├── install.sh
├── uninstall.sh
├── LICENSE
└── README.md
```

运行期生成的文件（不在仓库里）：

| 文件 | 内容 |
| --- | --- |
| `~/.cache/ai-quota/state.json` | 采集器写入的用量/余额快照（0600，无密钥） |
| `~/.cache/ai-quota/poller.lock` | 采集器文件锁 |
| `~/.config/ai-quota/ui-state.json` | Desklet 记住的折叠状态（只有布尔值） |
| `~/.config/ai-quota/config.json` | 可选：手动配置的 API key |

## 开发与测试

```bash
python3 -m unittest discover -s tests -v
```

45 个测试全部离线运行（不访问网络，使用临时目录里的假凭据库和 mock 响应），覆盖：

- OpenCode Go / DeepSeek 响应的正常、边界、畸形输入；`status != ok` 视作耗尽；百分比夹取与小数
- HTTP 401/403/429/其他状态、网络异常、非法 JSON、超大响应的错误映射；错误信息不包含 URL、key 或底层异常文本
- 凭据解析优先级（env → config → OpenCode DB → 旧版 auth.json → pi）、只读打开、忽略 OAuth 条目、损坏文件回退
- 成功写入快照（0600/0700、无密钥、无临时文件残留）
- 失败保留旧数据并标记 `stale`、首次失败不造假 0、单个服务失败不影响另一个
- 文件锁互斥、损坏的旧快照、CLI 的 `run`/`status`/`demo`、格式化输出、fixture 结构

真实接口**没有**在单元测试里调用；用 `python3 poller/poller.py run` 手动验证。

## 隐私

- 采集器只把 API key 发给各自的服务端点（`opencode.ai`、`api.deepseek.com`），不发送给任何其他地方；没有遥测。
- 状态文件、CLI 输出、日志里都不含 key、邮箱或原始响应；测试中有专门的断言。
- Desklet 只读取 `~/.cache/ai-quota/state.json` 和 `~/.config/ai-quota/ui-state.json` 并启动本地采集器，自己没有任何网络代码；`ui-state.json` 里只有各服务是否折叠的布尔值。
- `uninstall.sh` 会保留 `~/.config/ai-quota`（可能含手动填写的 API key 配置和折叠状态），不需要时请手动删除。

## License

MIT，见 [LICENSE](LICENSE)。
