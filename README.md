# SenseNovaProxy (Trade Proxy)

本地大模型 API 代理管理器。一个 Windows 桌面程序，把多个上游 LLM 端点包装成本地代理，
统一管理密钥、超时、限流与日志，内置管理控制台与系统托盘。

## 功能特性

- **多配置管理**：每个配置独立设置上游地址、模型、API Key、端口、超时、限流
- **密钥加密存储**：API Key 用 Windows DPAPI 加密落盘（前缀 `enc:v1:`，绑定当前用户）
- **参数化限流**：令牌桶限流，容量 / 时间窗口可按配置调整
- **本地管理控制台**：浏览器访问的深色主题面板，实时日志、启停、连接性测试
- **桌面外壳**：WebView2 单窗口 + 系统托盘，无 WebView2 时降级为系统浏览器
- **自动更新**：内置更新器，带 **SHA-256 清单校验**（防更新包被篡改）
- **无界面自检**：`--selftest` 用本地 mock 上游跑 60+ 断言，不产生真实计费

## 目录结构

```
源码/
├── trade_proxy_app.py   入口 + 自检 + main（装配层，只 import 不实现）
├── sn_config.py         配置 + 运行时状态（唯一全局状态持有者，DPAPI 加密）
├── sn_proxy.py          本地代理与实例管理（令牌桶限流）
├── sn_console.py        管理面板 HTML + 管理端点
├── sn_updater.py        自动更新（SHA-256 清单校验）
├── sn_ui.py             桌面外壳（托盘 / WebView2 / 单实例互斥）
├── ui_theme.py          深色主题设计令牌
├── build.py             构建发布管线（版本递增→自检→打包→E2E→投放）
├── SenseNovaProxy.spec  PyInstaller 打包配置
├── tests/               回归测试（本地 HTTP，不连真实上游）
├── assets/              图标资源
├── vendor/webview2/     WebView2 加载器 DLL
└── versions/            历史版本快照
```

分层单向依赖，箭头为静态导入方向，无循环依赖：

```
sn_config ← sn_proxy ← sn_console ← sn_ui
                ↑            ↑
             sn_config    sn_updater
```

## 构建

依赖：Python 3.11+、PyInstaller、pythonnet、WebView2 Runtime。

```bash
# 仅语法 + 分层契约检查 + 核心自检
python build.py --check

# 完整构建并投放更新包（版本递增 → 自检 → PyInstaller → 暗色 E2E → 投放）
python build.py --version V11.64

# 构建但不投放
python build.py --no-publish
```

无交互桌面 / CLR 初始化受限的环境可加 `--skip-e2e --skip-version-probe` 跳过
GUI 实跑校验（产物内嵌版本仍由 `--check` 校验）。

## 运行

```bash
SenseNovaProxy.exe              # 打开主窗口
SenseNovaProxy.exe --selftest   # 无界面自检
```

## 安全说明

- API Key 通过 Windows DPAPI 加密存储，绑定当前 Windows 用户，换机器/换用户无法解密
- `profiles.json` / `settings.json` / `logs.json` 等含密钥或用户数据的文件已在 `.gitignore`
  中排除，**请勿提交到版本库**
- 若曾在明文状态下备份过配置，请及时删除备份并考虑重置 API Key

## License

仅供学习与个人使用。
