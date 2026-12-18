# 抖音视频采集看板（Vue 3）

用于浏览 `script/douyin_videos.json` 采集结果的独立 Vue 3 + Vite 前端。

## 1. 放置采集数据

将采集脚本生成的 `script/douyin_videos.json` 复制到：

```text
public/data/douyin_videos.json
```

数据结构使用当前采集脚本的作者分组格式：

```json
{
  "authors": [
    {
      "author_url": "https://www.douyin.com/user/...",
      "author_info": {
        "nickname": "作者昵称",
        "douyin_id": "抖音号",
        "avatar": "头像 URL",
        "sec_uid": "sec_uid"
      },
      "videos": [
        {
          "aweme_id": "作品 ID",
          "desc": "视频文案",
          "create_time": 1797245949,
          "cover": ["封面 URL 1", "封面 URL 2"],
          "video_url": ["播放地址 1", "播放地址 2"]
        }
      ]
    }
  ]
}
```

`cover` 和 `video_url` 均按数组处理，前端优先使用数组中第一个非空地址。时间戳按 Unix 秒解析。

## 2. 本地运行

需要 Node.js 18 或更高版本：

```bash
npm install
npm run dev
```

打开终端输出的本地地址。

## 3. 构建部署

```bash
npm run build
```

构建产物位于 `dist/`，将其内容部署到 Nginx 静态目录即可。

如果部署在站点子路径（例如 `/douyin/`）：

```bash
# Linux / macOS
VITE_BASE=/douyin/ npm run build

# Windows PowerShell
$env:VITE_BASE="/douyin/"; npm run build
```

Nginx 需要为该子路径配置 SPA 回退到 `index.html`。

## 4. 页面功能

- 作者列表及作者头像、昵称、作品数量
- 作者筛选与全部作者视图
- 视频封面、文案、发布时间、作品 ID
- 搜索文案、作者昵称、抖音号和作品 ID
- 按发布时间正序 / 倒序排列
- 分批加载视频卡片
- 点击封面播放采集到的视频地址
- 桌面端与移动端自适应布局

## 5. 注意事项

- `public/data/douyin_videos.json` 是运行时读取的数据文件，不会在每次启动时自动从 Python `script/` 目录读取。
- 每次重新采集后，将新的 JSON 覆盖到该文件，页面点击“刷新数据”即可重新加载。
- 抖音图片或视频 URL 可能带有有效期签名；若资源过期或抖音 CDN 限制跨域 / Referer，浏览器可能无法显示或播放。这属于资源地址可用性问题，不代表 JSON 解析失败。
- 当前版本为纯静态前端，不依赖后端 API。
