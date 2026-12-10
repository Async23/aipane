# 标准 `.excalidraw` 场景

适用于 Excalidraw 网页版、桌面集成或代码仓库中的原生场景 JSON。文件顶层包含 `type: "excalidraw"`、`version: 2`、`elements`、`appState` 和 `files`；编辑时保留原有场景字段、图片文件数据、元素 ID 和绑定关系。已有图先做快照或版本记录，再改目标元素。

## 使用画布工具

优先使用环境里已有的 Excalidraw MCP 或 CLI；不要为了使用本 skill 再安装第二份 skill。CLI 可执行文件通常为 `excalidraw-canvas`；未安装时，可按工具文档使用 `npx -y mcp-excalidraw-server`。先运行 `excalidraw-canvas --help` 和相关子命令的 `help` 核对当前版本。

```sh
excalidraw-canvas import diagram.excalidraw --replace
excalidraw-canvas snapshot save before-edit
excalidraw-canvas describe
excalidraw-canvas export --out diagram.excalidraw
```

`import --replace` 会替换**当前服务画布**。先运行 `status`：已有无关元素或其他浏览器客户端时，改用独立的 `EXPRESS_SERVER_URL` / 专用画布与后台渲染页面。不要为测试占用正在使用的画布。无法隔离时，先保存当前场景快照，完成预览后立即恢复，并确认恢复的元素数；这只是隔离不可用时的退路。导入目标文件后，再为目标图保存 `before-edit` 快照。只有确定可以清空该画布时才使用 `clear --yes`。CLI 的 `add` / `apply` 可批量创建元素，`get` / `query` / `update` 可按 ID 编辑；不用从零重画已有图。

同一套 CLI 还支持 `delete <id>`、`arrange align|distribute|group|ungroup|lock|unlock|duplicate --ids ...`、`snapshot restore <name>`，以及 `mermaid <diagram.mmd>`。用户给出 Mermaid 时可以先转换，再调整布局；转换和截图通常都要有渲染页面。具体参数以本机 `excalidraw-canvas help <command>` 为准。

CLI 的简化元素输入可以这样写：

```json
[
  {"id":"client","type":"rectangle","x":80,"y":80,"width":200,"height":72,"text":"Client"},
  {"id":"api","type":"rectangle","x":360,"y":80,"width":200,"height":72,"text":"API"},
  {"type":"arrow","x":0,"y":0,"startElementId":"client","endElementId":"api"}
]
```

`text` 是该 CLI 的标签输入，工具会生成绑定文本；它不是原生 Excalidraw JSON 中随意可塞进矩形的字段。若直接修改原生 JSON，要同步维护文本的 `containerId`、形状的 `boundElements`、箭头的 `startBinding` / `endBinding`，并给新元素唯一 ID。保留现有元素的 ID、链接、图片 `fileId`、层级顺序和未改动字段。

## 预览与交付

用 `describe` 检查元素和连接，再用 `screenshot --out <file>.png` 看实际画面。截图通常需要连接到画布服务的渲染页面；若宿主限制浏览器，应使用后台或隔离页面并遵守宿主规则。截图失败时记录原因，选用已有应用的导出/预览功能，不能把未经检查的 JSON 当作已验证的视觉效果。

检查放大后的文字与箭头，再检查整图阅读顺序。保存后重新 `import` 导出的 `.excalidraw` 到独立画布或解析文件确认格式与元素数，并复查渲染。只有用户要求分享链接时才调用 `share`，因为它会上传场景。
