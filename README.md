# 羽毛球场地预约助手（郑州某大学 · 体育馆）

面向郑州某大学体育馆预约系统的本地预约辅助工具，支持 **Windows / macOS / Linux / Android（Termux）**，**仅依赖 Python 3 标准库**，无需安装任何第三方 Python 包。

> **隐私与合规提示**
> - 本工具仅监听本机 `127.0.0.1:8000`，所有账号、密码、校园网凭据和预约历史都保存在你自己的设备本地，不上传任何第三方服务器。
> - 请勿把本机生成的 `accounts.txt`、`campus_net.json`、`plan.json`、`vouchers/`、`run_logs/` 分享给他人或提交到 Git 仓库（`.gitignore` 已默认忽略）。

---

## 主要功能

- **网页图形界面（推荐，`gui.py`）**：
  - **账号管理**：支持添加 1～8 个统一身份认证账号；已存密码不会在网页接口回显，修改列表时留空密码即可保留原密码。
  - **自由组合（默认）**：任选 1～8 个账号与具体 1/4 格配对，支持跨场地、跨时段、随机分配。
  - **8 账号整场**：一键选中「同一片场连续两小时（4+4 格）」，按设定时间（默认 `07:01`）和间隔（默认 30 秒）依次提交并确认 0 元会员卡支付。
  - **自动预约计划**：提前选好目标日期、1 或 2 个灵活时段目标（支持不连续或不同场地）及备选规则，到点自动登录核验、拉表选场并提交。
  - **校园网自动认证（可选）**：内置 Dr.COM / ePortal 校园网检测与掉线自动重登（支持校内资源 `@inside`、校园电信/联通/移动等套餐）。
  - **今日凭证与预约历史**：汇总当天已确认订单与验票二维码，支持本机 SQLite 历史归档与断线任务恢复核对。
- **终端版（`book.py`）**：适合 8 账号整场交互式预约或 `--dry` 演练。
- **独立校园网认证工具（`campus_login.py`）**：支持探测认证网关、手动登录/注销、后台保活重连。

---

## 快速开始

### 1. 环境准备

只需 **Python 3.8+**，无需 `pip install`。

- **Windows / macOS / Linux**：安装 Python 3，克隆或下载本项目即可。
- **Android 平板 / 手机（Termux）**：
  1. 安装 Termux，打开后执行：
     ```bash
     pkg update && pkg install -y python git
     ```
  2. 拉取代码：
     ```bash
     git clone https://github.com/qngming717-hub/badminton-booking.git
     cd badminton-booking
     ```

### 2. 启动网页版并配置自己的账号（推荐）

连接校园网后，在项目目录运行：

```bash
python gui.py
```

脚本会启动本机服务并尝试自动打开浏览器访问 `http://127.0.0.1:8000`（若未自动打开，请手动在浏览器输入该地址）。

首次使用时，按以下两步填写你自己的信息：

1. **配置预约账号**：
   - 在网页 **「01 账号管理」** 中输入你自己的统一身份认证学号和密码，点击 **「保存并重新登录」**。
   - 账号会保存到项目目录的 `accounts.txt`（也可参考 [accounts.example.txt](accounts.example.txt) 手动创建）。
   - 如果只约 1～7 个格子，用网页默认的 **「自由组合」**；如果要凑整场连续 2 小时，需要 8 个账号。

2. **配置校园网自动认证（可选）**：
   - 如果你需要无人值守自动重登校园网，在网页顶部展开 **「校园网自动认证设置」**，填入你自己的校园网账号和密码，并选择你的运营商后缀：
     - `@inside`：校内资源（校内网，默认）
     - 无后缀 / `@dx` / `@lt` / `@unicom` / `@cmcc` / `@telecom`：按自己实际套餐选择
   - 凭据会保存到项目目录的 `campus_net.json`（参考 [campus_net.example.json](campus_net.example.json)）。
   - 如果不确定所在区域的认证网关地址或后缀，可以先在终端执行只读探测：
     ```bash
     python campus_login.py probe
     ```
     或使用交互式配置向导：
     ```bash
     python campus_login.py setup
     ```

---

## 日常使用说明

### 网页版预约

1. **手动预约**：早上 6:50 左右确认已连校园网并启动 `python gui.py` → 7:00:02 自动刷新当天可约表格 → 选择场地和格子 → 点击开始预约（7:01 前提交会自动倒计时等待到 07:01:00）。
2. **提前设定自动预约计划**：
   - 在网页 **「02 选择场地与时段」** 中切换到 **「自动预约计划」** 页签，选择目标日期（支持今天 / 明天 / 后天，默认明天），在表格中自由点选 **1 个或 2 个时段目标**（点 1 格 = 4 账号约 1 小时；点 2 格 = 8 账号约 2 个时段，支持不连续或不同场地），设置备选策略后勾选 **「启用自动预约」** 并点击 **「保存自动预约计划」**。
   - 到预约日当天：06:20 起每分钟检查校园网，06:50 与 06:58 核验账号登录态，07:00:02 拉取场地，07:01:00 按间隔依次下单；执行进度可在 **「03 执行情况」** 查看，已确认订单与验票二维码会汇总在 **「04 今日预约凭证」**。
   - 预约计划保存在本地 `plan.json`；执行完成后会自动停用，次日需重新启用。

### 终端版用法（仅 8 账号整场）

确保同目录已有包含 8 个账号的 `accounts.txt`：

```bash
# 正式模式
python book.py

# 演练模式（只展示场地与选择流程，不提交订单）
python book.py --dry
```

### 校园网命令行工具

```bash
python campus_login.py status                 # 检查 Wi-Fi、网关与场馆可达性（只读）
python campus_login.py probe                  # 探测认证页参数与运营商选项（只读）
python campus_login.py setup                  # 交互配置本机 campus_net.json
python campus_login.py login                  # 需要认证时自动登录（加 --force 强制提交）
python campus_login.py logout                 # 注销当前校园网会话
python campus_login.py daemon --interval 60   # 后台循环检测并掉线重连
```

---

## 常见自定义项

- **切换校区（科学 / 东风）**：
  - 网页版：页面顶部有「**科学 / 东风**」切换按钮，点一下即可切换（当前校区会显示在标题下方和自动预约计划里；切换会清空余位表并自动重新读取，设置保存在本机 `campus.json`，重启后保持）。
  - 终端版 `book.py`：把文件顶部的 `FIELD_TYPE_NO` 改为 `'03'`（科学羽毛球）或 `'13'`（东风羽毛球）。
- **Android Termux 快捷别名与开机自启（可选）**：
  - 可在 `~/.bashrc` 中按你的实际项目路径添加别名：
    ```bash
    alias web='python ~/badminton-booking/gui.py'
    alias book='python ~/badminton-booking/book.py'
    alias netlogin='python ~/badminton-booking/campus_login.py'
    ```
  - 如需在 Termux 开机时后台启动网页服务（需配合 Termux:Boot 或内置 boot 接收器），可执行：
    ```bash
    python gui.py --install-boot
    ```
  - 长时间后台运行时，建议在系统设置中将 Termux 电池策略设为「无限制」并关闭夜间断网/睡眠优化。

---

## 文件结构

| 文件 / 目录 | 说明 |
|---|---|
| `gui.py` / `ui.html` | 网页图形界面与本地 HTTP 服务（监听 `127.0.0.1:8000`） |
| `book.py` | 终端交互版预约脚本（8 账号整场） |
| `booking_core.py` | 网页版与终端版共用的登录核验、格子判重和订单统计 |
| `campus_login.py` | 校园网 Dr.COM / ePortal 认证、探测与保活模块 |
| `recovery.py` / `web_guard.py` | 断点任务恢复、后台进程守护与开机脚本安装 |
| `court_history.py` / `diagnostics.py` | 本机 SQLite 预约历史与网络/下单异常分类 |
| `accounts.example.txt` | 预约账号文件示例（复制为 `accounts.txt` 使用） |
| `campus_net.example.json` | 校园网配置文件示例（复制为 `campus_net.json` 使用） |
| `tests/` | 离线单元测试（不连接真实学校接口） |

---

## 运行测试

所有测试均为离线测试，不会向学校系统发起真实请求：

```bash
python -m unittest discover -s tests
```

> 可选前端离线测试：`tests/test_single_ui.cjs` 需 Node.js + `playwright-core` 环境后执行 `node tests/test_single_ui.cjs`。
