# SenseNovaProxy

[![Version](https://img.shields.io/badge/version-V11.63-blue)](#构建)
[![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)](#运行环境)
[![Python](https://img.shields.io/badge/python-3.11%2B-green)](#运行环境)

**本地大模型 API 代理管理器。** 一个 Windows 桌面程序，把多个上游 LLM 端点包装成本地代理，
统一管理密钥、超时、限流与日志，内置管理控制台与系统托盘。

## ✨ 功能特性

- **多配置管理** —— 每个配置独立设置上游地址、模型、API Key、端口、超时、限流
- **密钥加密存储** —— API Key 用 Windows DPAPI 加密落盘（前缀 `enc:v1:`，绑定当前用户，
  换机器 / 换用户无法解密）
- **参数化限流** —— 令牌桶算法，容量（`rate_capacity`）与时间窗口（`rate_window`）按配置调整
- **多种端点类型** —— 对话 / 文生图 / 图片编辑，内置 SenseNova、DeepSeek、GLM、Kimi 等模型表
- **本地管理控制台** —— 浏览器访问的深色主题面板，实时日志、启停、连接性测试；
  每次启动随机生成管理令牌（`MANAGER`），防止未授权访问
- **桌面外壳** —— WebView2 单窗口 + 系统托盘，无 WebView2 时自动降级为系统浏览器
- **自动更新** —— 内置更新器，带 **SHA-256 清单校验**（防更新包被篡改 / 损坏）
- **无界面自检** —— `--selftest` 用本地 mock 上游跑 60+ 断言，不产生真实计费

## 📁 目录结构

```
源码/
├── trade_proxy_app.py   入口 + 自检 + main（装配层，只 import 不实现业务）
├── sn_config.py         配置 + 运行时状态（唯一全局状态持有者，DPAPI 加密）
├── sn_proxy.py          本地代理与实例管理（令牌桶限流）
├── sn_console.py        管理面板 HTML + 管理端点
├── sn_updater.py        自动更新（SHA-256 清单校验）
├── sn_ui.py             桌面外壳（托盘 / WebView2 / 单实例互斥）
├── ui_theme.py          深色 / 浅色主题设计令牌
├── build.py             构建发布管线（版本递增 → 自检 → 打包 → E2E → 投放）
├── SenseNovaProxy.spec  PyInstaller 打包配置
├── requirements.txt     依赖清单
├── tests/               12 个回归测试（本地 HTTP，不连真实上游）
├── assets/              图标资源
├── vendor/webview2/     WebView2 加载器 DLL
└── versions/            历史版本快照
```

### 分层架构

单向依赖，箭头为静态导入方向，**无循环依赖**（由 `build.py --check` 强制守护）：

```
sn_config  ←  sn_proxy  ←  sn_console  ←  sn_ui
    ↑                           ↑
    └──────── sn_updater ───────┘

trade_proxy_app.py（装配层）在最上层 import 全部模块
```

- `sn_config` 是**唯一的全局状态持有者**，其他模块 `from sn_config import *`
  拿到容器引用后**就地修改**（`PROFILES[:]`、`SETTINGS.clear()`），
  可重新绑定的标量（如 `CONSOLE_PORT`、`HOME_OVERRIDE`）通过 `import sn_config as cfg` 访问
- 越靠上层越「应用」，底层不得反向 import 上层

## 🔧 运行环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| Windows | 10 / 11 | DPAPI 加密、WebView2、系统托盘 |
| Python | 3.11+ | 运行 / 构建 |
| pythonnet | ≥ 3.0.3 | .NET WinForms / WebView2 互操作 |
| PyInstaller | ≥ 6.0 | 打包单文件 exe |
| Pillow | ≥ 9.0 | 仅构建期截图验证，主程序不需要 |
| WebView2 Runtime | 最新 | 桌面 UI（缺失时降级为浏览器） |

```bash
pip install -r requirements.txt
```

## 🚀 运行

```bash
SenseNovaProxy.exe              # 打开主窗口（控制台默认 127.0.0.1:8790）
SenseNovaProxy.exe --selftest   # 无界面自检（mock 上游，不真实计费）
```

- **代理端口**：每个配置独立，默认 `8787`，可在面板修改
- **控制台端口**：默认 `8790`，可在「设置 → 常规」修改
- **管理令牌**：每次启动随机生成并注入网页，防止未授权访问控制台

## 🛠️ 构建

```bash
# 仅语法 + 分层契约检查 + 核心自检（不打包）
python build.py --check

# 完整构建并投放更新包
#   版本递增 → 自检 → PyInstaller → 暗色 E2E 截图回归 → 投放 更新/
python build.py --version V11.64

# 构建但不投放更新包
python build.py --no-publish

# 构建并直接替换 程序/ 里的 exe
python build.py --deploy
```

无交互桌面 / CLR 初始化受限的环境（如 CI、远程会话）可加：

```bash
python build.py --version V11.64 --skip-e2e --skip-version-probe
```

- `--skip-e2e`：跳过深色主题实跑截图回归
- `--skip-version-probe`：跳过 exe 版本运行期探针（产物内嵌版本仍由 `--check` 校验）

### 自动更新机制

更新有**两种来源**，启动时按顺序尝试：

1. **本地投放包** —— `更新/version.json`（构建产物直接投放，优先级最高）
2. **GitHub Release** —— 本地没有待装包时，自动查询仓库最新 Release 并下载

```json
{
  "version": "V11.63",
  "file": "SenseNovaProxy.exe",
  "size": 13345736,
  "sha256": "3f182582246c…"
}
```

程序检测到更新后，依次校验：MZ 头 → 体积 → **SHA-256 摘要** → 通过后替换自身并重启，
旧包归档到 `更新历史/`。清单缺 `sha256` 时回落到旧的 MZ + 体积校验（兼容手放的旧包）。

#### 从 GitHub Release 更新

发布新版本时，在 GitHub 上创建 Release 并上传两个附件：

| 附件 | 说明 |
|------|------|
| `SenseNovaProxy.exe` | 主程序 |
| `version.json` | 更新清单（**必须含 `sha256`**） |

客户端的 `sn_updater.py` 里配置仓库地址：

```python
GITHUB_REPO = "AltayStar/SenseNovaProxy"   # 留空即关闭在线检查
```

> ⚠️ **国内网络提示**：直连 `github.com` 下载常被重置连接（`WinError 10054`）。
> 可设置镜像前缀（如 `https://ghfast.top/`）：
>
> ```python
> GITHUB_DOWNLOAD_MIRROR = "https://ghfast.top/"
> ```
>
> 或临时用环境变量 `SN_GITHUB_MIRROR` 覆盖。镜像只改变下载通道，
> **SHA-256 校验仍在本地执行**，镜像无法伪造包内容。

## 🧪 测试

```bash
# 单个测试
python -m tests.test_opt_step1

# 全部回归（本地 HTTP，不连真实上游，不产生计费）
python -m tests.test_shared_view
python -m tests.test_rate_limit
python -m tests.test_autoupdate      # 端到端自动更新（需 GUI 环境）
```

## 🔒 安全说明

- **API Key 加密**：通过 Windows DPAPI 加密存储，绑定当前 Windows 用户，
  换机器 / 换用户无法解密（这是设计特性，不是缺陷）
- **敏感文件已排除**：`profiles.json` / `settings.json` / `logs.json` 等含密钥或用户数据的
  文件已在 `.gitignore` 中排除，**请勿手动提交到版本库**
- **管理令牌**：控制台每次启动随机生成 `MANAGER`，未持有令牌无法调用管理端点
- **更新包校验**：SHA-256 清单校验防止更新包被篡改或下载损坏
- **曾明文备份过配置？** 请及时删除备份，并考虑去上游平台**重置 API Key**

## 🤝 贡献

1. 从 `main` 切出开发分支：`git switch -c feat/xxx`
2. 改完跑 `python build.py --check` 保证自检通过
3. 提交并推送：`git push -u origin feat/xxx`
4. 开 Pull Request 合回 `main`

## 📄 License

仅供学习与个人使用。
