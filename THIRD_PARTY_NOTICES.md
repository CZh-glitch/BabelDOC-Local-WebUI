# Third-Party Open Source Notices

本项目（BabelDOC Local WebUI）调用或配合以下第三方开源项目运行。本项目源码仓库本身**不包含**第三方二进制文件、模型权重或字体文件；若你在本地环境安装或在发行版中打包便携包，请同时遵守各组件的开源许可协议。

| 组件名称 | 上游项目地址 | 许可证 | 说明 |
| :--- | :--- | :--- | :--- |
| **BabelDOC** | https://github.com/funstory-ai/BabelDOC | AGPL-3.0 | 核心 PDF 解析、版面还原、翻译调度与双语排版引擎 |
| **PyMuPDF (MuPDF)** | https://github.com/pymupdf/PyMuPDF | AGPL-3.0 / Commercial | PDF 页数读取、扫描类型预检与图层顺序校准 |
| **DocLayout-YOLO** | https://github.com/opendatalab/DocLayout-YOLO | AGPL-3.0 | BabelDOC 运行时加载的文档版面识别 ONNX 模型 |
| **OCRmyPDF** | https://github.com/ocrmypdf/OCRmyPDF | MPL-2.0 | 可选组件，用于为纯图片扫描 PDF 注入词级透明文字层 |
| **pikepdf** | https://github.com/pikepdf/pikepdf | MPL-2.0 | OCRmyPDF 使用的底层 PDF 结构读写库 |
| **fpdf2 / img2pdf** | https://github.com/py-pdf/fpdf2 | LGPL-3.0 | OCRmyPDF 渲染与图像封装依赖 |
| **Tesseract-OCR** | https://github.com/tesseract-ocr/tesseract | Apache-2.0 | OCRmyPDF 调用的本地文字识别引擎 |
| **Source Han / Noto / LXGW WenKai Fonts** | https://github.com/adobe-fonts/source-han-serif | SIL OFL 1.1 / Apache-2.0 | BabelDOC 排版嵌入的开源中文字体 |

## 发行便携版（Portable Release）合规提示

如基于本项目源码打包包含上述组件二进制的离线绿色便携包并在 GitHub Releases 分发，须遵守以下基本要求：

1. **AGPL-3.0**：完整公开包含本项目在内的对应源码及修改记录，并保留完整 `LICENSE` 文件。
2. **MPL-2.0 / LGPL-3.0 / GPL 依赖**：保留对应组件版权与许可证声明，提供上游源码获取方式；若对 MPL-2.0 组件文件做过本地修补（例如针对 Windows 下 `tesseract --version` / `--list-langs` 偶发空输出的容错重试），须同时公开对应修改文件或补丁说明。
3. **SIL OFL 1.1 字体**：不得单独售卖字体文件，且须保留原字体版权声明。
4. **请勿包含受版权保护的 PDF 论文原文或译文**，以及任何个人 API Key 或历史记录文件。
