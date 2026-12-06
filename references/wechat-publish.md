# 公众号发布集成

本 Skill 支持将生成的 Markdown 文章直接发布到微信公众号草稿箱，免去手动复制粘贴和排版调整的麻烦。

## 前置条件

发布功能需要满足以下条件，缺一不可：

### 1. 公众号类型与认证

- **必须**是已认证的微信公众号（服务号或订阅号均可，但必须完成微信认证）
- 未认证的订阅号没有素材管理和草稿箱 API 权限

### 2. 凭证获取

需要在微信公众平台获取：
- **AppID**：开发者 ID
- **AppSecret**：开发者密码

路径：设置与开发 → 基本配置 → 公众号开发信息

### 3. IP 白名单

调用 API 的服务器公网 IP 必须加入公众号的 IP 白名单。

路径：设置与开发 → 基本配置 → IP 白名单

如果调用时返回 `errcode: 40164`，就是 IP 不在白名单。把报错信息里提示的 IP 加进去即可。

### 4. 安全提醒

- **绝对不要**把 AppSecret 提交到公开仓库或分享给他人
- 优先使用环境变量注入，不要明文写在配置文件里
- 配置文件如果包含凭证，必须加入 `.gitignore`

## 使用方法

### 方式一：命令行发布

```bash
# 成稿质量、排版与合规确定性体检（落盘后交付前推荐执行）
python3 tools/publish_to_wechat.py article.md --check

# 最简用法（需要先配置凭证；未传 --cover 时自动生成空白占位封面上传，避免微信 40007 报错）
python3 tools/publish_to_wechat.py article.md

# 发布前本地预检（不调微信 API，校验微信接口上限、图片存在性与成稿规则）
python3 tools/publish_to_wechat.py article.md --cover cover.jpg --dry-run

# 指定封面图（或 --thumb-media-id 复用永久素材）与排版主题（warm / minimal / tech / editorial）
python3 tools/publish_to_wechat.py article.md --cover cover.jpg --theme tech

# 自动下载非微信图床的公网远程图片并转存至微信 CDN（含内网 SSRF 防护）
python3 tools/publish_to_wechat.py article.md --cover cover.jpg --upload-remote-images

# 指定配置文件
python3 tools/publish_to_wechat.py article.md --config ~/.config/wechat-writer/config.json

# 只生成 HTML 预览页，不上传（支持 --theme 与 --no-link-footnotes）
python3 tools/publish_to_wechat.py article.md --html-only
```

### 完稿后按需转换 HTML

生成完整文章并保存为 Markdown 文件后，必须先询问用户：`Markdown 文章已生成，是否需要转换为 HTML？`

只有用户明确选择“是”后，才执行以下命令，并把参数替换为实际 Markdown 文件绝对路径：

```bash
python3 "<Skill根目录>/tools/publish_to_wechat.py" "<Markdown 文件绝对路径>" --html-only
```

用户拒绝或尚未确认时不执行。转换成功后，脚本会在 Markdown 文件同目录生成同名 `.html` 文件；向用户返回该文件的实际路径。HTML 只保留可发布正文，自动剥离 Markdown 交付包中的“使用假设”“备选标题”“摘要”“封面图”“正文”包装标题、纯文字降级的 `> 【配图建议】` 块、转发文案和发布前检查；Markdown 源文件保持不变。转换失败时返回原始错误，不得声称文件已生成。

### 方式二：通过环境变量注入凭证（推荐）

```bash
export WECHAT_APP_ID="你的AppID"
export WECHAT_APP_SECRET="你的AppSecret"
python3 tools/publish_to_wechat.py article.md --cover cover.jpg
```

### 方式三：通过配置文件

在项目根目录创建 `.wechat-writer-config.json`（或 `config.local.json`），或在 `~/.config/wechat-writer/config.json` 创建用户级配置：

```json
{
  "wechat": {
    "app_id": "你的AppID",
    "app_secret": "你的AppSecret",
    "default_author": "作者名",
    "need_open_comment": true
  }
}
```

然后直接运行：

```bash
python3 tools/publish_to_wechat.py article.md
```

## Markdown 格式要求

发布工具对输入的 Markdown 有以下要求：

1. **首行必须是一级标题**（`# 标题`），作为文章标题
2. 正文支持以下 Markdown 语法：
   - 二级/三级/四级标题（`##` / `###` / `####`）
   - 加粗（`**文字**`）、斜体（`*文字*`）、删除线（`~~文字~~`）、重点轻高亮（`==文字==`）
   - 行内代码（`` `代码` ``）
   - 代码块（``` ```lang ```，自动渲染 Mac 极简顶栏与语言标签，并保护粘贴缩进）
   - 引用块（`> `）与 GFM 语义提示卡（`> [!TIP]` / `> [!IMPORTANT]` / `> [!WARNING]` / `> [!NOTE]`）
   - 无序列表（`- `）、任务列表（`- [ ]` / `- [x]`）、有序列表（`1. `）
   - Markdown 表格（兜底转为横向可滚兼容表格，并在 `--dry-run` 提示确认手机端宽度）
   - 图片（`![alt](url)`；本地正文图超过微信 1MB 上限时上传前自动尝试压缩）
   - 链接（`[文字](url)`）
   - 分隔线（`---`）

3. 不支持的语法会被当作普通段落处理

## HTML 排版规则

发布工具自动将 Markdown 转换为公众号编辑器兼容的 HTML，特点：

- 使用 inline 样式，不依赖外部 CSS，粘贴/上传后样式不丢失
- 支持四套内置零依赖主题：`warm`（默认暖橙）、`minimal`（极简黑白）、`tech`（深蓝科技）、`editorial`（杂志墨绿深度风），可通过 `--theme` 或 `brand.html_theme` 切换；`--check` 与 `--dry-run` 支持 `--json` 机读输出
- 自动将非微信域名外链转为「文本`[1]` + 文末参考链接编号脚注」（公众号正文不支持外部超链接）；可用 `--no-link-footnotes` 关闭
- 自动过滤“使用假设”“备选标题”“摘要”“封面图”“正文”包装标题、纯文字降级的 `> 【配图建议：...】` 内部指导块、转发文案、发布前检查和本次修改说明，不把交付信息或提示词混入公众号正文；发布草稿且未传 `--cover` 时会自动读取 `## 封面图` 区块中的本地封面路径上传
- `--html-only` 预览页顶部直观展示**封面图（2.35:1）+ 文章大标题 + 作者**，并支持 **桌面 680px / 手机 375px** 视图切换、完稿体检状态卡片；点击「一键复制正文」时自动只复制纯正文（不把标题和封面混入剪贴板），标题与摘要通过独立按钮复制
- 字体大小、行高、间距按移动端阅读优化
- 代码块有背景色和圆角，引用块左侧有色块标识，图片居中显示、最大宽度自适应

## 发布流程（由 Skill 自动调用时）

当用户要求"发布到公众号"或"发到草稿箱"时，Skill 按以下流程执行：

1. **检查前置条件**
   - 确认本 Skill 根目录下的 `tools/publish_to_wechat.py` 文件存在（跨项目调用时使用 `<Skill根目录>/tools/publish_to_wechat.py` 绝对路径，不要假设脚本在用户当前业务目录）
   - 检查是否配置了 AppID 和 AppSecret（环境变量或配置文件）
   - 用脱敏 AppID 确认目标公众号，不输出 AppSecret
   - 确认用户已授权本次创建草稿，并说明不会自动群发
   - 缺少任何一项，列出需要用户补齐的内容，不继续

2. **确认完整文章文件与封面状态**
   - 复用已保存的 Markdown 成稿文件（若尚未保存则先落盘），确认首行是一级标题 `# 标题`
   - 优先复用成稿 `## 封面图` 区块中已生成的本地封面文件；仅当用户发布外部旧稿、尚未生成封面且当前环境有图片工具时，才按 `cover-image.md` 补生成一张本地封面图

3. **调用发布脚本**
   - 调用前复述目标账号的脱敏 AppID、文章标题和封面状态
   - 执行 `python3 "<Skill根目录>/tools/publish_to_wechat.py" "<文章路径>"`（未传 `--cover` 时自动读取 `## 封面图` 中的封面，也可显式传 `--cover "<封面路径>"`）
   - 捕获输出和错误

4. **返回结果**
   - 成功：返回 media_id 和草稿箱查看指引
   - 失败（40164 IP 白名单）：告知用户需要添加的 IP，等待用户完成后重试
   - 失败（其他错误）：展示原始错误信息，给出排查建议

## 常见错误与处理

| 错误码 | 原因 | 处理方法 |
|--------|------|---------|
| 40164 | IP 不在白名单 | 把报错提示的 IP 加到公众号 IP 白名单 |
| 40001 | AppSecret 错误或 token 失效 | 检查 AppID / AppSecret 是否正确 |
| 40007 | media_id 无效 | 封面图上传失败，检查图片格式和大小 |
| 45009 | 接口调用超过上限 | 等待次日重置，或减少调用频率 |
| 45047 | 草稿数量超过上限 | 删除一些旧草稿 |
| 48001 | 账号未认证（正文图片上传） | 未认证公众号无正文图片上传权限，改用外部图片链接或手动替换 |
| 网络错误 | 无法连接微信服务器 | 检查网络连接和防火墙 |

## 能力边界

- ✅ **支持**：创建草稿、上传封面图（超过 2MB 自动尝试压缩；未提供时自动生成空白占位封面避免 `40007`）、Markdown 转公众号 HTML
- ✅ **支持**：正文本地图片自动上传到素材库并替换为 CDN URL（加 `--upload-remote-images` 时可安全转存公网远程图片）
- ❌ **不支持**：直接群发/发布（必须在公众号后台手动确认发布）
- ❌ **不支持**：批量发布多篇
- ❌ **不支持**：复杂自定义 CSS 模板（内置 `warm` / `minimal` / `tech` / `editorial` 四套移动端优化主题）

> 为什么不支持自动发布？微信公众号平台要求发布前必须有人工确认环节，这是平台规则，也是对内容负责。自动发布存在误发风险。
