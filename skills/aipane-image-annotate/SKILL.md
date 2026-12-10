---
name: aipane-image-annotate
description: 在原图上无损叠加高精度标注（线框、荧光高亮、箭头、编号徽章、标签、马赛克打码、聚光灯），支持按手绘草图差分对齐定位、明暗底自适应墨迹吸附与逐通道像素零劣化审计。用户要求“给截图/图片做标注”“照草图在原图上重画圈选”“高亮某几行”“加箭头/编号/打码”且需要保留原图画质时使用；纯手绘拓扑/ER 图走 aipane-er-diagram 或 aipane-excalidraw。
---

# 原图无损精准标注契约

将标注意图以声明式 `spec.json` 叠加到原始底图上，交付与底图同分辨率、非标注区域逐通道零变化的无损 PNG。

## 1. 保真红线（A 类硬边界，2026-12-10 实测背景）

- **底图与草图职责不对称**：聊天客户端粘贴图片时常静默缩放到固定长边（如 `1568` / `2000` / `2048` px）并转有损 JPEG（实测常见 `4:2:0 Q85`）。**草图（`sketch`）仅作意图定位参考，允许压缩副本；底图（`base`）严禁使用客户端压缩副本**。
- **门禁拦截即停止**：`probe` / `render` 返回退出码 `2` 时立即停止渲染，不得私自放行或静默重编码。优先改用 `clipboard` 取原文件/无损图、`recent` 列出近期截图候选请用户选定，或向用户索取磁盘原图路径；多候选时严禁静默盲选。
- **唯一豁免与不可豁免项**：仅当用户明确确认原件本身即有损（如原文件就是 JPEG/有损 WebP）时，才传 `--allow-lossy` 放行并在最终答复注明。不可豁免项（文件缺失、SHA-256 冲突、16-bit、CMYK、动画图、非 `1` 的 EXIF 方向、HEIC）必须先无损预处理或核对原文件，不得绕过。
- **摘要锁定**：经 `probe` 核验后的原图建议把 `base_sha256` 写入 `spec.json`，防止从探测到渲染期间误换文件。

## 2. 核心命令签名

统一入口 `python3 <skill目录>/scripts/annotate.py <cmd> ...`，所有子命令均支持 `--json`。`probe` / `clipboard` / `recent` 为纯 Python 3.9+ 标准库零依赖；`propose` / `snap` / `render` / `verify` 需 Pillow。

```bash
# 1) 保真门禁与无损原图获取（零第三方依赖）
python3 <skill目录>/scripts/annotate.py probe --base <原图> [--sketch <草图>] [--origin path|clipboard-file|clipboard-png|clipboard-tiff|screenshot] [--allow-lossy] --json
python3 <skill目录>/scripts/annotate.py clipboard --out <输出路径> [--allow-lossy] --json
python3 <skill目录>/scripts/annotate.py recent [--dir <目录>] [--limit 10] [--minutes 30] --json

# 2) 草图差分定位与明暗底自适应墨迹吸附（需 Pillow）
python3 <skill目录>/scripts/annotate.py propose --base <原图> --sketch <草图> [--out <proposals.json>] [--allow-lossy] --json
python3 <skill目录>/scripts/annotate.py snap --base <原图> --box X0,Y0,X1,Y1 [--mode ink-line|ink-token|ink-union|none] [--search-pad PX] [--regions <json>] [--allow-lossy] --json

# 3) 分块 4× 超采样渲染与磁盘重读逐通道审计（需 Pillow）
python3 <skill目录>/scripts/annotate.py render --spec <spec.json> --out-dir <输出目录> [--allow-lossy] --json
python3 <skill目录>/scripts/annotate.py verify --base <原图> --output <annotated.png> --resolved <resolved.json> [--allow-lossy] --json
```

- **唯一规范参考**：编写 `spec.json` 前按需查阅 `references/spec.md`（完整 v1 schema、7 种原语字段、自适应几何默认公式、`groups` 分组对齐语义、明暗双底色板与门禁细则）。
- **定位与渲染契约**：`propose` 自动对草图做 EXIF 方向归一化并校验宽高比误差 `<= 1%`；`snap` 用外围 4px 环最小方差边估计局部底色，明暗主题通用；`render` 逐原语做局部 4× 超采样合成，透传 `icc_profile` 与 `dpi`，并产出 `annotated.png`、`resolved.json`、`manifest.json` 及 `checks/` 1:1 / `NEAREST` 2× 复核裁片（带序号前缀，路径见 `manifest.json`）。
- **退出码分流**：
  - `0` 成功；`1` 参数或 schema 错误。
  - `2` 底图保真门禁拦截 → 停止渲染，按第 1 节获取原图或确认豁免。
  - `3` 剪贴板无图、工具缺失或截图源不可用 → 提示用户改供文件路径。
  - `4` 草图与底图宽高比偏差 `> 1%` → 核对两图是否同源，勿强行拉伸。
  - `5` 缺 Pillow，或含 CJK 文本但链上无可用中文字体 → 安装 Pillow 或通过 `defaults.font_path` / `$ANNOTATE_FONT` 指定中文字体（严禁静默画豆腐块）。
  - `6` 磁盘重读逐通道像素审计失败 → 检查脏掩码与越界/重叠后修正重渲，不得交付受损图。

## 3. 完成态验收标准（B 类）

1. **像素零劣化**：输出宽高与 `base` 完全一致，`manifest.json` 中 `outside_changed_pixels == 0`——空心 `frame` 内部文字像素与 `spotlight` 焦点洞内部像素必须保持零改动；不透明底图输出 `RGB` PNG，带透明通道或 PNG `tRNS` 色键透明底图保持 `RGBA` PNG。
2. **视觉与几何一致**：同列同类标注用 `groups` 统一左/右边界与等高；荧光高亮默认 `blend: "auto"` 按底图局部亮度自适应浅底 `multiply` / 深底 `screen` 柔和叠加；马赛克 `redact` 严格仅采样框内像素且不继承隐式留白，不向框外泄漏。
3. **回读复核（按宿主能力分流）**：
   - **有看图能力的宿主**：必须读回 `annotated.png` 及关键 `checks/*@2x.png` 裁片核验贴合度、留白与遮挡，发现偏差改 `spec.json` 迭代重渲直到干净。
   - **无看图能力的宿主**：以 `manifest.json` 机器验收指标（`outside_changed_pixels == 0`、无告警）收口，并在最终答复注明“当前宿主无视觉回读能力，待用户目视复核”。

## 4. 跨 Agent 交付边界

- 技能本身不绑定任何机器私有路径或特定看图软件；图片展示与打开方式遵循当前宿主规则，文档与诊断示例中的用户目录路径统一归一化为 `~`。
- 最终答复必须写明：`annotated.png` 绝对路径、输出像素尺寸、底图来源（`origin`）、门禁结果（含软信号或 `--allow-lossy` 说明）以及逐通道像素审计结论（`outside_changed_pixels`）。
