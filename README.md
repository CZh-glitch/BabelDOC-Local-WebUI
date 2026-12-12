# BabelDOC Local WebUI

基于开源项目 [funstory-ai/BabelDOC](https://github.com/funstory-ai/BabelDOC) 开发的本地化 PDF 学术文献翻译工作台，以英文转中文为主，提供单文件离线 `.html` 交互界面、扫描件（Scanned PDF）自动识别与 OCRmyPDF 前置处理。

> **【非官方声明】** 本项目是基于 `funstory-ai/BabelDOC` 构建的第三方本地 Web 界面与工作流封装，与原项目官方（funstory-ai）无隶属关系。核心 PDF 解析、版面还原与双语排版能力均由 BabelDOC 提供。

---

## 界面预览

![BabelDOC Local WebUI 界面预览](docs/screenshot.jpg)

---

## 核心特性

- **极简离线 `.html` 工作台**：单文件自包含（零外部 CDN 与在线字体依赖），本机浏览器保存偏好配置；即使不启动后端服务，也可实时生成等效的 PowerShell CLI 命令。
- **灵活的模型 API 配置**：兼容 OpenAI 协议接口，内置智谱 BigModel、DeepSeek、OpenAI、硅基流动、阿里云 DashScope 等常用预设，支持自定义 Base URL 与模型名称，提供翻译前**一键测试 API 连通性与延迟**。
- **双模式输出路径与三版本选择**：
  - 填文件夹路径时按 BabelDOC 规范输出；填 `.pdf` 文件路径（或使用原生「另存为」弹窗）时按指定文件名保存。
  - 支持 **纯中文（`--no-dual`）**、**中英对照（`--no-mono`）**、**双版本同时输出**，并实时预览最终输出文件路径。
- **扫描件（Scanned PDF）自动处理**：
  - 选中 PDF 后自动预检文字层密度与整页扫描图覆盖率，区分常规文字版 / 含文字层扫描件 / 纯图片扫描件。
  - 含隐藏文字层的老扫描件自动启用 BabelDOC `--auto-enable-ocr-workaround` 白底覆盖翻译。
  - 纯图片扫描件（或勾选强制重识别）自动调用 **OCRmyPDF** 写入词级透明文字层，并在送入 BabelDOC 前自动执行**图层置顶校准**（避免扫描底图遮挡译文）与高体积扫描图压缩。
- **实时进度与断点续翻**：通过 SSE 实时展示各阶段进度、运行日志、耗时与 Token 统计；支持中途停止并保留已翻段落缓存与 OCR 缓存；支持指定页码范围（如先填 `1` 试跑首页）。
- **本地隐私保护**：后端仅监听 `127.0.0.1`（纯 Python 标准库，零额外依赖）；API Key 仅通过进程标准输入（stdin）传递给本地执行器，不暴露于进程命令行，不写入历史记录。

---

## 快速开始（Windows 10 / 11）

### 方式一：一键脚本安装与启动

1. 前置要求：已安装 [Python 3.10+](https://www.python.org/) 与 [uv](https://docs.astral.sh/uv/)（若未装 `uv`，可在 PowerShell 运行 `winget install -e --id astral-sh.uv`）。
2. 双击运行根目录下的 **`一键安装环境.bat`**，自动安装 `BabelDOC` 与 `OCRmyPDF`（国内网络会自动检测并使用镜像加速）。
3. 如需翻译**纯图片扫描件**，还需安装 [Tesseract-OCR](https://github.com/UB-Mannheim/tesseract/wiki)（常规电子版 PDF 与含隐藏文字层的老扫描件无需安装 Tesseract 即可直接翻译）。
4. 双击运行 **`启动PDF翻译工具.bat`**，保持控制台窗口开启，浏览器将自动打开本地工作台。

### 方式二：命令行手动安装与运行（Windows / macOS / Linux）

```bash
# 1. 安装 BabelDOC（核心必需）
uv tool install --python 3.12 BabelDOC

# 2. 安装 OCRmyPDF（可选，用于纯图片扫描件）
uv tool install --python 3.12 ocrmypdf

# 3. 启动本地 Web 服务
python babeldoc_app/server.py
```

启动后访问终端输出的地址（默认为 `http://127.0.0.1:18765/`）。

---

## 扫描件（Scanned PDF）处理说明

在界面的「扫描件处理策略」中可按需切换：

| 策略 | 适用场景 | 执行方式 |
| :--- | :--- | :--- |
| **智能自动（推荐）** | 大多数文献 | 常规 PDF 直接翻译；含隐藏文字层的老扫描件自动启用 BabelDOC 白底覆盖；纯图片扫描件自动先运行 OCRmyPDF 再送入 BabelDOC |
| **强制 OCRmyPDF 重建文字层** | 旧文献自带出版商 OCR 错字较多 | 强制执行 `ocrmypdf --force-ocr` 重建词级透明文字层与图层校准，再覆写翻译 |
| **仅开启 BabelDOC 扫描件覆盖** | 未安装 Tesseract 时处理老扫描件 | 跳过 OCRmyPDF，直接开启 `--auto-enable-ocr-workaround` |
| **关闭扫描件兼容** | 严格排查扫描件 | 保持 BabelDOC 原版默认检测行为，遇扫描件报错退出 |

---

## 提速与并发参数建议

在界面「高级翻译参数」中可调节以下选项显著提速：

1. **调高「接口并发 QPS 限制」**：BabelDOC 的并发线程数默认等于 `qps`。若设为 `1` 为严格串行，设为 `5`～`10` 通常可提速 **4～7 倍**。
   - 付费高速模型（如 `glm-4.7-flashx`、`deepseek-chat`、`gpt-4o-mini`、`qwen-plus`）：建议从 `5`～`8` 起步；若运行日志无 `429` 限流警告，可继续上调至 `10`～`15`。
   - 免费池模型（如免费版 Flash）：建议保持 `2`～`4`，避免频繁触发限流。
2. **按需关闭「自动提取专业术语表」**：开启该项会在正式翻译前先全篇扫描提取术语，约占总耗时与总 Token 的 25%～35%。常见领域常规文献可取消勾选以提速。
3. **关闭推理思考模式**：对带思考开关的模型（如 GLM-4.7 / DeepSeek 系列），保持「关闭思考」可大幅降低单段响应延迟。

---

## 项目结构

```text
BabelDOC-Local-WebUI/
├── babeldoc_webui.html      # 单文件离线 Web 界面
├── 启动PDF翻译工具.bat      # Windows 一键启动脚本（纯 ASCII + CRLF）
├── 一键安装环境.bat         # Windows 依赖一键安装脚本
├── babeldoc_app/
│   ├── server.py            # 本地 HTTP + SSE 后端（仅 Python 标准库）
│   └── worker.py            # BabelDOC + OCRmyPDF 结构化执行器
├── LICENSE                  # GNU AGPL-3.0 开源许可证
├── THIRD_PARTY_NOTICES.md   # 第三方开源组件与许可声明
└── README.md
```

---

## 致谢与开源协议

本项目基于以下优秀开源项目构建，详细许可清单见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)：

- [funstory-ai/BabelDOC](https://github.com/funstory-ai/BabelDOC)（AGPL-3.0）
- [PyMuPDF](https://github.com/pymupdf/PyMuPDF)（AGPL-3.0）
- [OCRmyPDF](https://github.com/ocrmypdf/OCRmyPDF)（MPL-2.0）
- [Tesseract-OCR](https://github.com/tesseract-ocr/tesseract)（Apache-2.0）

本项目整体遵循 **GNU Affero General Public License v3.0 (AGPL-3.0)** 开源协议发布，详见 [LICENSE](LICENSE)。
