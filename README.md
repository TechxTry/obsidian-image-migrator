# Obsidian 本地图片迁移工具

将 Obsidian 笔记中的本地图片批量上传到图床，并自动将笔记内的图片链接替换为远程 URL。

## 功能特性

- **可视化配置界面**：基于本地 Web 页面，在浏览器中完成所有配置，无需命令行
- **智能路径解析**：完整支持 Obsidian 的图片引用方式
  - 纯文件名（`![](image.png)`）—— 在整个 Vault 内搜索
  - 相对路径（`![](assets/image.png)`）
  - URL 编码路径（`![](Exported%20image%2020260505-0.png)`）
- **灵活的上传接口**：支持任意 `multipart/form-data` 文件上传接口（PicGo 自建中转等），可配置字段名和鉴权 Header
- **实时日志**：迁移过程中日志和进度条实时更新
- **可选删除本地图片**：上传成功后自动清理本地文件（需手动勾选）
- **跨平台**：支持 macOS、Windows、Linux

## 环境要求

- Python 3.8+
- pip

## 安装

```bash
# 克隆或下载项目后进入目录
cd obsidian-image-migrator

# 安装依赖
pip install -r requirements.txt
```

## 启动

```bash
python3 app.py
```

启动后会自动在浏览器中打开 `http://127.0.0.1:18765`。

## 使用步骤

1. **选择 Vault 路径**：点击「选择目录」按钮，选择你的 Obsidian 笔记根目录
2. **填写上传接口 URL**：填入你的 PicGo 中转上传接口地址
3. **按需填写鉴权信息**：如果接口需要 Token 认证，填写 Header 名称和值；不需要则留空
4. **确认文件字段名**：上传接口接收文件的字段名，默认 `image`，按实际接口要求修改
5. **点击「保存配置」**：配置会保存到同目录的 `config.json`，下次启动自动读取
6. **点击「开始迁移」**：程序开始扫描并上传，日志区实时显示进度

## 配置项说明

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| Vault 路径 | Obsidian 笔记根目录的绝对路径 | — |
| 上传接口 URL | 图床上传接口地址 | — |
| 鉴权 Header 名称 | HTTP 鉴权请求头名称，如 `Authorization` | `Authorization` |
| 鉴权 Header 值 | 鉴权值，如 `Bearer your-token`，无鉴权留空 | — |
| 上传文件字段名 | `multipart/form-data` 中文件字段的名称 | `image` |
| 请求超时（秒） | 单次上传请求的超时时间 | `30` |
| 上传成功后删除本地图片 | 勾选后上传成功的本地图片将被删除 | 关闭 |

## 上传接口返回格式

程序会自动从接口响应中提取图片 URL，支持以下常见格式：

```json
{ "url": "https://..." }
{ "data": { "url": "https://..." } }
{ "data": [ { "url": "https://..." } ] }
{ "result": "https://..." }
```

如果接口直接返回 URL 字符串也同样支持。

## 注意事项

- **建议首次使用前备份 Vault**，或确保笔记在版本控制（如 Git）下
- 程序只处理本地路径的图片，已经是 `http/https` 远程链接的图片会自动跳过
- 同一张图片被多个笔记引用时，只上传一次，多处链接同步替换
- 上传成功后才会修改笔记内容，上传失败的图片链接保持原样不变

## 项目结构

```
obsidian-image-migrator/
├── app.py          # 主程序（Web 服务 + 迁移逻辑）
├── requirements.txt
├── config.json     # 运行后自动生成，保存配置
└── README.md
```

## 依赖

- [Flask](https://flask.palletsprojects.com/) — 本地 Web 服务
- [Requests](https://docs.python-requests.org/) — HTTP 上传请求
