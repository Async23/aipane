# Obsidian Excalidraw `.excalidraw.md`

这是 Obsidian Excalidraw 插件的 Markdown 文件，不是把标准 `.excalidraw` JSON 改扩展名。它通常包含 frontmatter、`# Excalidraw Data`、`## Text Elements`、可选的 `## Element Links`，以及 `## Drawing` 中的 `json` 或 `compressed-json` 代码块。插件默认启用压缩保存；**严禁将 `compressed-json` Base64 原文读入上下文或手工转录**，也不要为“方便编辑”全局关闭 `compress`。

## 1. 改图路由：先定改动范围，再选工具

编辑已有图时，严禁默认“重写整份构图脚本 → 全量替换画布”。先用紧凑摘要看清实时画布，再按改动范围选最小成本路径：

| 序号 | 改动类型 | 优先路径 | 保留手改与撤销 |
| --- | --- | --- | --- |
| 1 | 改字、改色、改链接、移动/删少量元素、贴着已有框补 1–3 个节点 | `scripts/obsidian_excalidraw.py patch`（底层走插件 2.30.0+ 原生 `:apply`） | 100% 保留其余元素、用户手改与单步撤销 |
| 2 | 在画布空地新增独立图块、切换已有分区方向（LR/TB）、或新增/重构一组对比行串与矩阵 | `scripts/obsidian_excalidraw.py upsert-zone`（AI 只写几十行声明式 JSON） | 仅更新目标 `zone`，画布其他区与用户批注零触碰；同 `zone` 内自动识别并保留用户手拖/改色（除非显式 `--force-layout`）；保留单步撤销 |
| 3 | 仅改配套释义笔记正文（块 ID 未变） | 宿主原生文件编辑工具改 Markdown 笔记 | 无需触碰画布 |
| 4 | 首次从零建复杂多区整图，或用户明确要求跨全图重排 | 优先拆分为多个声明式 `upsert-zone` 分步落盘，或写紧凑构建脚本复用实测与校验 | 写盘前须检查用户已保存手改与外部链接，不可静默覆盖 |

## 2. 复用内置脚本与原生 CLI（2.30.0+）

本 skill 自带零依赖辅助脚本 [scripts/obsidian_excalidraw.py](../scripts/obsidian_excalidraw.py)，封装了运行中 Obsidian 插件的原生 CLI（`obsidian-excalidraw-plugin:read / apply / export / selection`）与 `ExcalidrawLib.measureText`，免去每轮重复编写 300+ 行测量、建框、连线与导出合成脚手架。调用官方 Obsidian CLI 时，固定将 `vault=<Vault名>` 放在子命令之前：

```sh
HELPER="<skill目录>/scripts/obsidian_excalidraw.py"

# 1) 读紧凑摘要（含包围盒、空地建议坐标、每个框/箭头 ID 与文字、已管理 zone，零 Base64）
python3 "$HELPER" summary --vault <Vault> --path "Excalidraw/demo.excalidraw.md"

# 2) 局部原子补丁（updateText 自动实测并扩宽容器，支持 anchor:"right" 或 shiftRight:true 避免挤碰右侧兄弟；addNode 支持 near 相对定位并自动校正文字色为 #1e1e1e）
python3 "$HELPER" patch --vault <Vault> --path "Excalidraw/demo.excalidraw.md" --ops '[
  {"op":"updateText","id":"agtRt000","text":"多模态识图 Agent"},
  {"op":"update","id":"scnBx000","theme":"amber","role":"root"},
  {"op":"addNode","key":"tip1","text":"单张几分~两毛","theme":"blue","near":{"id":"closEl00","side":"right","gap":36}},
  {"op":"addEdge","from":"closEl00","to":"tip1","theme":"blue"}
]'

# 3) 空白区新增或局部重排一个声明式分区（flow 支持 LR/TB；matrix/rows 支持列对齐对比表）
python3 "$HELPER" upsert-zone --vault <Vault> --path "Excalidraw/demo.excalidraw.md" --spec-file /tmp/zone.json
# 跨会话更新同一分区时，可先取回上次保存在画布中的声明式 spec：
python3 "$HELPER" get-spec --vault <Vault> --path "Excalidraw/demo.excalidraw.md" --zone <zone名>

# 4) 分级渲染预览（原生 :export 裁剪 + 透明底自动叠加浅/深背景，输出到 Vault 外目录零残留）
python3 "$HELPER" preview --vault <Vault> --path "Excalidraw/demo.excalidraw.md" \
  --out-dir /tmp/exc-preview --zone <zone名> --modes both

# 5) 一键结构化硬校验（8 位无下划线 ID、双向绑定、metadataCache 块引用解析、溢字与框重叠、dirty=false）
python3 "$HELPER" verify --vault <Vault> --path "Excalidraw/demo.excalidraw.md"
```

### 原生 CLI 实测契约与注意事项（直接调用时必守）

当直接运行 `obsidian vault=<Vault> obsidian-excalidraw-plugin:*` 时，先用 `:status` 确认 `nativeCLI: true, ready: true`，按需用 `:schema action=apply|read|export|create` 核对参数，并遵守四条实测细则：

1. **刷新 `revision` 再提交**：`:open` 刚打开画布返回的 `revision` 在视图水合后会立刻递增；必须先 `:open`，再 `:read source=live detail=summary` 取得新鲜 `revision`，连同唯一 `requestId` 一起传给 `:apply`（遇到 `STALE_REVISION` 须重读并重新判断意图）。
2. **新增彩色框体补设文字色**：原生 `:apply` 的 `label` 对象不接受 `strokeColor`，新建绑定文字默认继承容器边框色，深色模式下对比度偏弱；新增后须从回执 `idMap` / `createdIds` 找到绑定文字 ID 并补设 `#1e1e1e`（内置 `patch` 已自动处理）。
3. **改字变长同步调宽**：仅 `update` 绑定文本的 `text` 时，容器宽度不会自动扩大，文字可能意外折行；应先经 `ExcalidrawLib.measureText` 实测新宽度，同批 `update` 容器 `width`（内置 `updateText` 已自动处理）。
4. **选区协作**：用户说“改我选中的这几个框”时，直接调用 `:selection` 或 `summary --selected-only` 获取精确元素与绑定文字 ID，不靠猜。

## 3. 硬契约与手改保护

1. **元素 ID 必须为恰好 8 位且不含下划线（`^[A-Za-z0-9-]{8}$`）**：Obsidian Excalidraw 解析 `## Text Elements`（`/\s\^(.{8})[\n]+/g`）与 `## Element Links`（`/^(.{8}):\s*(.*)$/gm`）强制要求恰好 8 个字符，且 Obsidian 官方块 ID 规则仅认 ASCII 字母、数字与连字符（不含 `_`）。新建元素统一生成 8 位 `[A-Za-z0-9-]` ID；已有合法 8 位 ID 原样保留，避免破坏外部引用。
2. **禁止仅凭 `dirty === false` 认定无人手改**：插件默认每 15 秒自动保存，用户手动拖框或改色落盘后 `dirty` 同样为 `false`。编辑已有图时必须**基于当前实时场景**增量提交（`patch` / `upsert-zone` / `ExcalidrawAutomate`），严禁拿旧会话临时脚本直接整表覆写。`upsert-zone` 会在元素的 `customData.excalidrawSkill` 中记录几何与配色签名，二次重排时自动跳过用户手改或 `locked: true` 的元素（仅当用户明确要求“重排方向/整体重排”时才传 `--force-layout`）。
3. **保留用户撤销栈**：画布已打开时，原生 `:apply` 与带 `captureUpdate: ExcalidrawLib.CaptureUpdateAction.IMMEDIATELY` 的增量 `updateScene` 均会将本次修改记为一笔完整可撤销操作；**不要例行调用 `excalidrawAPI.history.clear()`** 清空用户的撤销历史。同时同步维护 `leaf.view.excalidrawData.textElements` 与 `elementLinks` 并调用 `await leaf.view.forceSave(true)`。
4. **未打开文件与双格式导出**：新建空白图可用 `:create` 或写入未压缩 `json` Drawing 后再由插件打开接管。不要用 `excalidraw-canvas export --out *.excalidraw.md` 直接覆盖已有 Obsidian 契约图——该工具可能把 `viewBackgroundColor` 改成 `#ffffff` 且不输出 `## Element Links` 与链接样式 frontmatter；若作双格式草稿导出，必须按源场景恢复背景色、圆角、frontmatter 与链接段。

## 4. 悬停释义卡与元素链接（短词画布模式）

框内保持极简短词、详细解释外挂到配套笔记时，使用 Obsidian 原生的 **Element Links + `^block-id` 块引用** 组合：

- 画布 frontmatter 设置 `excalidraw-link-prefix: ""` 与 `excalidraw-link-brackets: false`（隐藏插件默认前缀图标与 `[[...]]`，保持短词框干净）。
- 图形元素设置 `link: "[[<相对路径无后缀>#^<block-id>]]"`，并在 `## Element Links` 登记 `<8位元素ID>: [[<相对路径无后缀>#^<block-id>]]`；配套笔记用 `^block-id` 标注段落或 callout（配套 Markdown 笔记用宿主原生文件编辑工具修改）。
- 新增或修改链接后，须用 `verify`（底层调用 `app.metadataCache.getFirstLinkpathDest` 与 `getFileCache(file).blocks`）实测每个目标与块 ID 均可解析。

## 5. 分级验证（按改动风险取证）

所有写盘后**必做** `verify`（核对磁盘 frontmatter、`## Text Elements`、`## Element Links`、Drawing 闭合、`dirty: false`、8 位 ID、绑定、链接解析、溢字与框重叠）。视觉目检按风险分级，避免小改也做全套重渲染：

| 序号 | 改动类型 | 视觉目检要求 |
| --- | --- | --- |
| 1 | 仅改配套释义正文或换链接目标（画面文字/色/布局未动） | 执行 `verify` 确认全部链接与块 ID 解析通过即可，无需导图 |
| 2 | 改文字、局部加少量框与箭头、空白区新增单块且沿用已验证色板 | 用 `preview --area` 或 `--zone` 导出变更区域局部裁剪图（单浅色或按需双色）目检留白、箭头端点与无遮挡；需要确认外围边界时补一张整图缩略 |
| 3 | 首次成图、新增/修改配色、跨区结构重排、透明底/字体变更 | 用 `preview --modes both` 导出保存后的完整浅色与深色合成图（如透明底叠加宿主浅/深背景），核对文字对比度、无白底反色黑块、整体阅读路径与无穿框 |

若目标文件未在插件中打开，先 `:open` 加载保存后的文件再跑 `verify` 与 `preview`，确保验证的是插件实际解析渲染出的最终结果；发现任何问题立即修补并复验。
