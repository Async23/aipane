# `aipane-image-annotate` 规范参考（唯一事实来源）

本文档定义 `aipane-image-annotate` 的 `spec.json` v1 schema、7 种标注原语、自适应几何公式、分组对齐、明暗双底色板、退出码、跨平台采集源与保真门禁判据。

---

## 1. 坐标系统与顶层 `spec.json`（Schema v1）

- **像素坐标系**：原点位于底图左上角 `(0, 0)`，矩形采用**半开区间** `[x0, y0, x1, y1)`（宽 = `x1 - x0`，高 = `y1 - y0`，整数像素）。
- **归一化坐标**：任一原语可用归一化字段替代像素坐标，渲染前按底图实际 `(base_w, base_h)` 线性映射并取整，再进入 `snap` 与 `padding` 流程：
  - `norm_box: [nx0, ny0, nx1, ny1]`（`0.0..1.0`）→ `box`
  - `norm_at: [nx, ny]` → `at`
  - `norm_points: [[nx, ny], ...]` → `points`
  - `norm_holes: [[nx0, ny0, nx1, ny1], ...]` → `holes`
- **颜色格式**：支持 `#RRGGBB`、`#RGB` 或 `[R, G, B]`（0..255 整数三元组）。
- **`padding` 简写规则**：
  - 单整数 `p` → `[p, p, p, p]`
  - 二元组 `[px, py]` → `[px, py, px, py]`（左、上、右、下）
  - 四元组 `[left, top, right, bottom]` → 四边独立外扩像素
- **越界矩形与覆写底图保护**：
  - 所有带矩形框的原语裁剪至画布 `[0, 0, base_w, base_h)` 时，若与画布交集为空（完全越界），以退出码 `1` 报错，严禁夹紧为 1px 边条污染画布边缘。
  - `render` 写入任何产物前核对 `annotated.png`、`resolved.json`、`manifest.json` 及全部计划 `checks/` 文件路径是否与 `base` 指向同一文件，冲突则立即以退出码 `1` 报错，严禁覆盖原图。

| 序号 | 顶层字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `version` | `int` | 是 | — | 必须为 `1` |
| 2 | `base` | `string` | 是 | — | 原始底图路径（渲染时重跑保真门禁） |
| 3 | `base_sha256` | `string` | 否 | `null` | 期望底图 SHA-256（小写十六进制）；不匹配触发不可豁免退出码 `2` |
| 4 | `origin` | `string` | 否 | `"path"` | 底图来源标签：`path` / `clipboard-file` / `clipboard-png` / `clipboard-tiff` / `clipboard-jpeg` / `screenshot` |
| 5 | `defaults` | `object` | 否 | `{}` | 全局默认参数：`stroke_width`、`radius`、`font_size`、`font_path`、`padding`；字段省略或为 `null` 时走自适应公式 |
| 6 | `groups` | `object` | 否 | `{}` | 命名分组对齐配置，键为组名，值为 `{align_left, align_right, equal_height}` |
| 7 | `marks` | `array<object>` | 是 | — | 有序标注列表，按数组顺序依次叠加合成 |

---

## 2. 自适应默认几何公式

令 `short = min(base_w, base_h)`。当原语自身与 `defaults` 均未显式指定时，使用以下确定性公式（以 1255px 矮边高分截图为例，括号内为参考值）：

| 序号 | 参数 | 公式 | `short = 1255` 参考值 |
|---:|---|---|---|
| 1 | `stroke_width` | `max(2, round(short * 0.0028))` | `4` px（`short=1000` 为 `3` px） |
| 2 | `radius` | `max(4, stroke_width * 2)` | `8` px |
| 3 | `font_size` | `max(14, round(short * 0.018))` | `23` px |
| 4 | `padding` | `[max(6, round(short * 0.007)), max(5, round(short * 0.005))]` | `[9, 6]` px |
| 5 | `redact.block_size` | `max(8, round(short / 150))` | `8` px |

---

## 3. 七种标注原语详解

所有原语共享可选字段 `id`（字符串，建议显式提供如 `"m1"`，用于生成带序号前缀的 `checks/` 复核裁片与审计定位；缺省时按索引自动生成）和必填字段 `type`。

### 3.1 `frame`（线框）

| 序号 | 字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `box` / `norm_box` | `[int×4]` / `[float×4]` | 二选一 | — | 目标矩形 |
| 2 | `snap` | `string` | 否 | `"none"` | `"none" \| "ink-line" \| "ink-token" \| "ink-union"` |
| 3 | `padding` | `int \| [2] \| [4]` | 否 | 自适应 | 吸附后外扩留白（省略且未设 `defaults.padding` 时走自适应默认；显式 `0` 为零留白） |
| 4 | `group` | `string` | 否 | `null` | 所属对齐分组名 |
| 5 | `color` | color | 否 | `#DC2626` | 描边颜色 |
| 6 | `stroke_width` | `int` | 否 | 自适应 | 线宽（像素） |
| 7 | `radius` | `int` | 否 | 自适应 | 圆角半径（先解析当前 `stroke_width` 再算 `max(4, stroke_width * 2)`）；`0` 表示直角矩形 |
| 8 | `dashed` | `bool` | 否 | `false` | 是否虚线描边 |
| 9 | `dash_pattern` | `[int, int]` | 否 | `[stroke_width*3, stroke_width*2]` | 虚线 `[实段, 空段]` 长度 |

- **像素保护不变量**：脏掩码仅包含描边环及抗锯齿边缘（虚线模式共享精确 4× 虚线描边覆盖掩码），**空心框内像素受到保护，必须 0 变化**。

### 3.2 `highlight`（荧光高亮）

| 序号 | 字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `box` / `norm_box` | `[int×4]` / `[float×4]` | 二选一 | — | 高亮区域 |
| 2 | `snap` | `string` | 否 | `"none"` | 墨迹吸附模式 |
| 3 | `padding` | `int \| [2] \| [4]` | 否 | 自适应 | 外扩留白（省略且未设 `defaults.padding` 时走自适应默认；显式 `0` 为零留白） |
| 4 | `group` | `string` | 否 | `null` | 所属对齐分组名 |
| 5 | `color` | color | 否 | `#FEF08A` | 荧光底色 |
| 6 | `blend` | `string` | 否 | `"auto"` | `"auto" \| "multiply" \| "screen" \| "alpha"` |
| 7 | `alpha` | `int (0..255)` | 否 | `multiply` 默认 `255`；`screen` / `alpha` 默认 `96` | 混合强度（`blend="auto"` 下浅底走 `multiply` 取 `255`、深底走 `screen` 取 `96`） |
| 8 | `radius` | `int` | 否 | 自适应 | 圆角半径 |

- **`blend: "auto"` 判据**：计算底图在目标区域内的亮度中值 `Y`（BT.601）：`Y >= 140` 判定为浅底，采用精确 `multiply`（默认 `alpha: 255`）保留深色字迹锐利度；`Y < 140` 判定为深底，采用 `screen`（默认 `alpha: 96`）柔和亮色叠加，避免把浅色文字压暗。在含透明通道底图上执行 `alpha` / 深底高亮时按 Porter-Duff `src-over` 同步更新 alpha；有效覆盖率为 0（如 `alpha == 0`）的像素不进入脏掩码。

### 3.3 `arrow`（箭头）

| 序号 | 字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `from` + `to` | `[int, int]` | 与 `points` 二选一 | — | 直线起点与箭头指向终点 |
| 2 | `points` / `norm_points` | `[[x, y], ...]` | 与 `from/to` 二选一 | — | 至少 2 个点的折线路径，末段画实心三角箭头 |
| 3 | `color` | color | 否 | `#DC2626` | 箭杆与箭头颜色 |
| 4 | `stroke_width` | `int` | 否 | 自适应 | 箭杆线宽 |
| 5 | `head_length` | `int` | 否 | `max(10, stroke_width * 4)` | 实心三角箭头长度 |
| 6 | `head_width` | `int` | 否 | `max(8, stroke_width * 3)` | 实心三角箭头底宽 |
| 7 | `dashed` | `bool` | 否 | `false` | 箭杆是否虚线 |
| 8 | `dash_pattern` | `[int, int]` | 否 | 同 `frame` | 虚线节奏 |

### 3.4 `badge`（编号徽章）

| 序号 | 字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `text` | `string` | 是 | — | 短标识文本（如 `"1"`、`"2"`、`"A"`） |
| 2 | `at` / `norm_at` | `[int, int]` / `[float, float]` | 二选一 | — | 徽章中心点 |
| 3 | `bg` | color | 否 | `#DC2626` | 背景填充色 |
| 4 | `fg` | color | 否 | `#FFFFFF` | 前景文字色 |
| 5 | `border` | color \| `null` | 否 | `null` | 可选外描边颜色 |
| 6 | `font_size` | `int` | 否 | 自适应 | 字号 |
| 7 | `min_radius` | `int` | 否 | `max(12, round(font_size * 0.72))` | 最小半径；宽字符或多位编号按真实字宽平滑扩展为胶囊 |

### 3.5 `label`（文字标签）

| 序号 | 字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `text` | `string` | 是 | — | 标签正文（支持多行 `\n` 与自动换行） |
| 2 | `at` / `norm_at` | `[int, int]` / `[float, float]` | 二选一 | — | 锚点坐标 |
| 3 | `anchor` | `string` | 否 | `"left"` | `"left" \| "right" \| "center" \| "top-left"` |
| 4 | `bg` | color | 否 | `#FFFFFF` | 底衬填充色 |
| 5 | `fg` | color | 否 | `#0F172A` | 文字颜色 |
| 6 | `border` | color \| `null` | 否 | `#CBD5E1` | 底衬边框色（`null` 表示无边框） |
| 7 | `font_size` | `int` | 否 | 自适应 | 字号 |
| 8 | `padding` | `int \| [2] \| [4]` | 否 | `[10, 6]` | 内边距 |
| 9 | `radius` | `int` | 否 | `6` | 底衬圆角半径 |
| 10 | `max_width` | `int` \| `null` | 否 | `null` | 最大行宽（像素），超出按字宽折行 |

- **CJK 字体解析链**：`$ANNOTATE_FONT` → `defaults.font_path` → macOS 系统字体（`/System/Library/Fonts/PingFang.ttc` 优先 SC Regular、`Hiragino Sans GB.ttc`、`STHeiti Light.ttc`）→ Linux `fc-match :lang=zh -f '%{file}'` 及常见 Noto CJK / WenQuanYi 路径 → Latin 兜底（DejaVu / Helvetica）。
- **硬拦截**：若 `text` 含 CJK 字符（如 `\u4e00-\u9fff` 等）但链上无可用 CJK 字体，必须以退出码 `5` 明确失败，严禁静默渲染豆腐块。

### 3.6 `redact`（打码遮挡）

| 序号 | 字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `box` / `norm_box` | `[int×4]` / `[float×4]` | 二选一 | — | 打码区域 |
| 2 | `style` | `string` | 否 | `"mosaic"` | `"mosaic"`（块均值马赛克）或 `"solid"`（纯色块） |
| 3 | `color` | color | 否 | `#0F172A` | `style="solid"` 时的填充色 |
| 4 | `block_size` | `int` | 否 | `max(8, round(min(W,H)/150))` | `style="mosaic"` 时的马赛克块边长（像素） |

- **零隐式留白、禁分组与禁吸附**：`redact` **不支持 `group` 且不支持非 `"none"` 的 `snap`**（传入均返回退出码 `1`），且**绝不继承** `defaults.padding` 或自适应默认留白，严格使用用户声明的矩形（与画布 `[0, 0, W, H)` 求交集；交集为空时以退出码 `1` 报错），渲染与审计共用同一精确框。
- **隐私边界与透明加权不变量**：`"mosaic"` 严格只对 `box` 内部像素按块求均值，**严禁采样或改动 `box` 外部像素**；RGBA 底图按 alpha 加权平均 RGB（`sum(c * a) // sum(a)`，`sum(a) == 0` 时 RGB 归零），alpha 独立取均值，避免完全透明像素的隐藏 RGB 混入可见区域。

### 3.7 `spotlight`（聚光灯压暗）

| 序号 | 字段 | 类型 | 必填 | 默认值 | 说明 |
|---:|---|---|---|---|---|
| 1 | `holes` / `norm_holes` | `[[x0,y0,x1,y1], ...]` | 二选一 | — | 一个或多个保持原样的焦点洞区域 |
| 2 | `radius` | `int` | 否 | `8` | 焦点洞圆角半径（4× 抗锯齿边缘） |
| 3 | `dim_color` | color | 否 | `#0F172A` | 洞外压暗遮罩基色 |
| 4 | `dim_alpha` | `int (0..255)` | 否 | `115` | 洞外压暗不透明度 |

- **像素保护不变量**：脏掩码是焦点洞集合的补集，**每个焦点洞内部像素必须 0 变化**。

---

## 4. 墨迹吸附（`snap`）与分组对齐（`groups`）

### 4.1 局部背景估计与吸附模式

在局部搜索窗外围取 4px 宽的四条外环边，选择**像素方差最小的一条边**取其中值 RGB 作为局部背景（同时兼容浅底/深底并自动规避相邻面板接缝），再以最大通道差 + 自适应噪声下限提取墨迹：

| 序号 | `snap` 模式 | 语义与适用场景 |
|---:|---|---|
| 1 | `none` | 不吸附，直接使用输入 `box` |
| 2 | `ink-union` | 返回搜索窗内全部墨迹的紧凑包围盒，适合图标、徽标或多行区块 |
| 3 | `ink-line` | 按水平投影分行，取与输入框垂直重叠最大的文本行，并收缩至输入框邻域内的连续墨迹，适合整行文本高亮/框选 |
| 4 | `ink-token` | 先定位主文本行，再按列间隙切分 token/词块列表，返回与输入框重叠词块的并集并在 JSON 中附带全行 `tokens`，适合精准圈出单个字段名/模型名 |

### 4.2 解析流水线与 `groups` 语义

`render` 对每个带 `box` 的原语按确定性顺序解析几何：`norm_box` 映射 → `snap` 吸附 → `padding` 外扩 → `groups` 分组对齐 → 画布边界裁剪 `[0, base_w] × [0, base_h]`。

- `align_left: true`：同组全部成员将左边界 `x0` 对齐至组内最小 `x0`。
- `align_right: true`：同组全部成员将右边界 `x1` 对齐至组内最大 `x1`。
- `equal_height: true`：同组全部成员以各自垂直中心为轴，将高度统一扩展至组内最大高度；当同列相邻成员纵向接近时执行防重叠保护，避免相邻行框边碰撞。

---

## 5. 明暗双底推荐色板

| 序号 | 标注角色 | 浅底推荐（`Y >= 140`） | 深底推荐（`Y < 140`） | 说明 |
|---:|---|---|---|---|
| 1 | 主强调线框 / 箭头 (`frame`/`arrow`) | `#DC2626`（朱红）或 `#2563EB`（钴蓝） | `#F87171`（亮珊瑚红）或 `#60A5FA`（天蓝） | 保证与背景对比度 >= 4.5:1 |
| 2 | 次要分组线框 (`frame`) | `#3848C0`（靛蓝） / `#059669`（翠绿） | `#818CF8`（亮靛） / `#34D399`（薄荷绿） | 多组区分时同组统一色系 |
| 3 | 荧光高亮 (`highlight`) | `#FEF08A`（暖黄）/ `#80DAF7`（浅青）配合 `multiply`（默认 `alpha: 255`） | `#FDE047` / `#38BDF8` 配合 `auto`（自动 `screen`，默认 `alpha: 96`） | `blend: "auto"` 按底图亮度自动切换 |
| 4 | 编号徽章 (`badge`) | `bg: #DC2626`, `fg: #FFFFFF` | `bg: #EF4444`, `fg: #FFFFFF`, `border: #0F172A` | 深底可加暗色描边分离背景 |
| 5 | 文字标签 (`label`) | `bg: #FFFFFF`, `fg: #0F172A`, `border: #CBD5E1` | `bg: #1E293B`, `fg: #F8FAFC`, `border: #475569` | 与截图主题反向或强边框区分 |
| 6 | 打码 / 聚光灯 (`redact`/`spotlight`) | `solid/dim_color: #0F172A`, `dim_alpha: 115` | `solid/dim_color: #020617`, `dim_alpha: 135` | 洞内像素严格零修改 |

---

## 6. 完整 `spec.json` 示例

### 6.1 最小单标注示例

```json
{
  "version": 1,
  "base": "~/Desktop/screenshot-original.png",
  "marks": [
    {
      "id": "m1",
      "type": "frame",
      "box": [120, 260, 480, 292],
      "snap": "ink-line",
      "color": "#DC2626"
    }
  ]
}
```

### 6.2 多标注完整示例（覆盖全部 7 种原语与分组对齐）

```json
{
  "version": 1,
  "base": "~/Desktop/screenshot-original.png",
  "base_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "origin": "path",
  "defaults": {
    "stroke_width": null,
    "radius": null,
    "font_size": null,
    "font_path": null,
    "padding": null
  },
  "groups": {
    "rows": {
      "align_left": true,
      "equal_height": true
    }
  },
  "marks": [
    {
      "id": "spot1",
      "type": "spotlight",
      "holes": [[52, 134, 680, 340]],
      "radius": 8,
      "dim_color": "#0F172A",
      "dim_alpha": 115
    },
    {
      "id": "hl1",
      "type": "highlight",
      "box": [115, 278, 453, 301],
      "snap": "ink-line",
      "padding": [9, 7, 9, 7],
      "group": "rows",
      "color": "#80DAF7",
      "blend": "auto",
      "radius": 5
    },
    {
      "id": "box1",
      "type": "frame",
      "box": [115, 278, 185, 301],
      "snap": "ink-token",
      "padding": [9, 7, 9, 7],
      "group": "rows",
      "color": "#3848C0",
      "stroke_width": 3,
      "radius": 5,
      "dashed": false
    },
    {
      "id": "arr1",
      "type": "arrow",
      "from": [620, 290],
      "to": [468, 290],
      "color": "#DC2626",
      "stroke_width": 3,
      "head_length": 14,
      "head_width": 10
    },
    {
      "id": "b1",
      "type": "badge",
      "text": "1",
      "at": [635, 290],
      "bg": "#DC2626",
      "fg": "#FFFFFF",
      "font_size": 18
    },
    {
      "id": "lbl1",
      "type": "label",
      "text": "核心入口",
      "at": [660, 290],
      "anchor": "left",
      "bg": "#FFFFFF",
      "fg": "#0F172A",
      "border": "#CBD5E1",
      "font_size": 20,
      "padding": [10, 6]
    },
    {
      "id": "red1",
      "type": "redact",
      "box": [100, 500, 300, 530],
      "style": "mosaic",
      "block_size": 12
    }
  ]
}
```

---

## 7. 统一退出码（`0–6`）

| 退出码 | 常量名 | 含义 | 处理动作 |
|---:|---|---|---|
| `0` | `EXIT_OK` | 执行成功，所有门禁与机器审计断言通过 | 进入视觉/数值验收与交付 |
| `1` | `EXIT_ERROR` | 一般运行错误、CLI 参数解析失败、`spec.json` schema 校验失败、矩形与画布交集为空，或 `render` 输出路径会覆盖底图 | 根据 stderr/JSON 修正参数、路径或 spec |
| `2` | `EXIT_GATE_REJECTED` | 底图未通过保真门禁（未豁免有损底图、不支持位深/色彩/动画与多页/EXIF 或 XMP 方向、HEIC、或 `base_sha256` / `resolved.json` 中 `base.sha256` 不一致） | 停止渲染或审计；获取原图、无损转换，或仅在用户确认原件即有损时追加 `--allow-lossy` |
| `3` | `EXIT_CAPTURE_FAILED` | 采集源不可用或不明确（剪贴板无图、缺 `wl-paste`/`xclip`、目录无近期截图） | 提示用户提供原图路径或重新复制原图 |
| `4` | `EXIT_ALIGNMENT_FAILED` | 草图与底图对齐失败（宽高比偏差 `> 1%` 或坐标空间非法） | 核对草图是否对应当前原图或被裁切 |
| `5` | `EXIT_MISSING_DEPENDENCY` | 缺少运行时依赖（未安装 Pillow，或文本含 CJK 字符但无可用 CJK 字体） | 安装 Pillow（`python3 -m pip install pillow`）或通过 `$ANNOTATE_FONT` / `defaults.font_path` 指定中文字体 |
| `6` | `EXIT_VERIFY_FAILED` | 磁盘重读逐通道像素完整性审计失败（尺寸不符、`outside_changed_pixels > 0`，或受保护框内/焦点洞内像素被改动） | 严禁交付；检查 `manifest.json` 定位越界原因后修正重渲 |

---

## 8. 跨平台采集源与保真门禁判据

### 8.1 OS 剪贴板与近期截图发现

| 序号 | 平台 | `clipboard` 提取优先级（无损优先） | `recent` 截图目录解析 |
|---:|---|---|---|
| 1 | macOS | JXA (`osascript -l JavaScript`) 调 `AppKit.NSPasteboard`：先检查独立图片条目数，存在多个独立图片 item 时返回退出码 `3`（不静默取第一张）；单图按 ① 本地 `file://` URL（零重编码直用原文件）→ ② `public.png` 原始字节直写 → ③ `public.tiff` 先写临时文件并对**原始 TIFF 直接运行保真门禁**（识别 JPEG/有损 WebP 压缩、CMYK、16-bit、多页 TIFF），通过或经 `--allow-lossy` 豁免后才经 `sips -s format png` 无损转 PNG（保留原件门禁判定与 `waived` 记录，同时返回落盘 PNG 的 `saved_sha256`）；若仅有 `public.jpeg` 则标 `origin="clipboard-jpeg"` 交由门禁审查 | `defaults read com.apple.screencapture location`，缺省回退 `~/Desktop` |
| 2 | Linux | 按 `WAYLAND_DISPLAY` / `DISPLAY` 探测 `wl-paste` 或 `xclip`：① `text/uri-list` 本地 `file://` → ② `image/png`（仅有 `image/jpeg` 时诚实标 `clipboard-jpeg` 交门禁） | 未传 `--dir` 时，合并扫描 `xdg-user-dir PICTURES` 下的常见本地化截图子目录（如 `Screenshots`、`截图`、`截屏`、`螢幕截圖`）与 `PICTURES` 根目录（缺省回退 `~/Pictures` 及上述子目录），按真实路径去重并按修改时间倒序截断；传 `--dir` 时仅扫描该目录 |

- `clipboard` 一律先写入 `--out` 同目录临时文件并完成门禁校验，确认通过后才原子替换到 `--out`；**任何提取或门禁失败均清理临时文件，严禁覆盖已有 `--out` 目标文件**。
- `recent` 始终按修改时间倒序返回 `{path, width, height, format, size_bytes, mtime_iso}` 候选列表，**存在多候选时不静默盲选**。

### 8.2 保真门禁硬拦截与软信号判据表

门禁实行**角色不对称原则**：`sketch` 永远不因有损压缩被拒绝；以下规则仅约束 `base` 底图。

| 序号 | 级别 | 触发条件 | `--allow-lossy` 可豁免 | 状态 / 退出码 | 说明 |
|---:|---|---|---|---|---|
| 1 | 硬拦截 | 文件不存在、不可读或无法识别图像头 | 否 | `rejected` / `2` | 核对路径与文件完整性 |
| 2 | 硬拦截 | 提供了 `expected_sha256` / `base_sha256` 且与实测 SHA-256 不符 | 否 | `rejected` / `2` | 防止流程中误替换底图 |
| 3 | 硬拦截 | 16-bit 位深（16-bit PNG / TIFF）、CMYK 色彩空间（JPEG / TIFF）、多帧/多页/多图（动态 GIF、多页 TIFF、多图 MPO JPEG `APP2 MPF`、含独立默认封面的 APNG 或 `num_frames > 1` 的 APNG、动态 WebP） | 否 | `rejected` / `2` | 需先无损转换为 8-bit RGB/RGBA 单帧静图 |
| 4 | 硬拦截 | `base` 存在非 `1` 的方向元数据（`exif_orientation not in (None, 1)`，覆盖 JPEG/TIFF/WebP EXIF、TIFF Tag `700` XMP、JPEG `APP1 XMP`、WebP `XMP ` 块、PNG `eXIf`、PNG `iTXt`/`tEXt`/`zTXt` 中的 Adobe XMP `tiff:Orientation` 与 ImageMagick `Raw profile type exif`，以及渲染期 `getexif()` 双保险） | 否 | `rejected` / `2` | 旋转归一化会改变原像素与尺寸，需先显式无损固化方向 |
| 5 | 硬拦截 | `HEIC` / `AVIF` 容器、`DNG` 相机原件（Tag `50706`）或首图为缩略图且带 `SubIFDs`（Tag `254` bit 0 + Tag `330`）的 TIFF | 否 | `rejected` / `2` | 需先无损导出全尺寸 PNG，避免误用缩略预览图 |
| 6 | 硬拦截（可豁免） | 有损编码：`JPEG`、有损 WebP（`VP8 `）、JPEG 压缩 TIFF（Tag 259 = 6/7/34892）或 WebP 压缩 TIFF（Tag 259 = `50001` 且任一条带/图块非 `VP8L`） | **是**（仅用户明确确认原件即有损） | 默认 `rejected` / `2`；豁免后 `waived` / `0` | 同时附加取证诊断：`4:2:0` 色度抽样、DQT 估算质量、长边命中 `{1568, 2000, 2048}`、与 `sketch` 同尺寸 `4:2:0` JPEG |
| 7 | 软信号 | 无损图（PNG / TIFF / `VP8L`），但长边命中常见客户端缩放档位 `{1568, 2000, 2048}` | 不阻断 | `warn` / `0` | 写入 `soft_signals`，提醒核实是否为缩放后重存 |
| 8 | 软信号 | `origin == "path"` 且路径命中常见附件/缓存目录模式（`attachments`、`pasted-image`、`uploaded_media`、`.user_uploaded`、`/tmp/`、`/var/folders/`、`Caches`） | 不阻断 | `warn` / `0` | 仅对 `origin == "path"` 生效，避免本工具自身剪贴板临时落盘误报 |

---

## 9. 产物结构与磁盘重读逐通道审计

`render --spec <spec.json> --out-dir <dir>` 输出以下文件：

- `<dir>/annotated.png`：无损 PNG（`optimize=True`），仅在色彩空间匹配（`icc[16:20] == b"RGB "`）时原样透传 `icc_profile`，无色彩转换时同步保留原 PNG 的 `gAMA` / `cHRM` / `sRGB` / `cICP` 块，并透传纯 `float` 二元组 `dpi`（灰度/Lab 底图提升为 RGB/RGBA 时尝试经 `ImageCms` 转 sRGB，不盲嵌不匹配 ICC）；不透明底图输出 `RGB`，含透明通道或 PNG `tRNS` 色键透明底图统一展开并保持 `RGBA`。
- `<dir>/resolved.json`：解析完归一化映射、墨迹吸附与分组对齐后的最终几何坐标、底图 `base.sha256` 与脏掩码依据（若底图经 `clipboard` 从 TIFF 转 PNG 获取，可直接取返回值中的 `saved_sha256` 写入 `spec.base_sha256`）。
- `<dir>/checks/<nn>_<safe_id>.png`：围绕每个标注的 1:1 原像素上下文裁片（带 1-based 两位序号前缀如 `01_...png`，确保非 ASCII / 中文 ID 绝不互相覆盖）；同一 `--out-dir` 重渲并审计成功后，自动清理上轮 `manifest.json` 遗留的过期 `checks/` 裁片，防止旧未打码裁片残留。
- `<dir>/checks/<nn>_<safe_id>@2x.png`：基于 `NEAREST` 重采样的 2× 放大复核裁片（`manifest.json` 记录具体路径及 `magnification: 2, resampling: "nearest"`）。
- `<dir>/manifest.json`：汇总底图/输出元信息、门禁结果、全部裁片索引与 `verify` 逐通道审计结果。

**磁盘重读逐通道审计（`verify`）**：
1. 独立执行 `verify` 时，先从 `resolved.json` 读取 `base.sha256` 并作为 `expected_sha256` 传入保真门禁核对（与底图摘要不匹配则返回退出码 `2`）。
2. 从磁盘重新打开 `base` 与 `annotated.png`，核验尺寸严格一致；任一侧含透明通道或 PNG `tRNS` 色键透明时，自动统一展开为 `RGBA` 并将 `A` 通道纳入逐通道比对。
3. 将图像拆分为 R/G/B(/A) 独立通道逐像素计算绝对差并取最大通道差（规避 Pillow RGBA `ImageChops.difference(...).getbbox()` 按 alpha 裁边漏检 RGB 篡改的盲区）。
4. 扣减由 `resolved.json` 构造的精确有效覆盖脏掩码（`frame` 仅描边环、虚线 `frame`/`arrow` 共用精确虚线掩码、`spotlight` 仅焦点洞并集外部、有效不透明度为 0 的像素不入脏掩码），断言 `outside_changed_pixels == 0`；同时按逐 mark 合成前后差分核验每个 mark 至少改动 1 个像素（若为 0 则记告警）。不满足时返回退出码 `6`。
