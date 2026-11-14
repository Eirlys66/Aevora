# 日常区主界面素材

使用本对话已确认的人设卡和“窗畔微光”底图：上方为鸯青 Soren，下方为溯光 Astar。原图分别保存于工作区素材目录 `aevora-daily-soren-assets`、`aevora-daily-astar-assets`、`aevora-daily-background`。

- `*-character.webp`：1024×1536，保留原始透明通道，质量94压缩。
- `*-card-background.webp`：1774×887，质量92压缩，不含文字或界面。
- `background.webp`：941×1672，日常区独立页面底图。
- `soren-snowdrop.webp`：从雪花莲透明原图等比缩至220×293，质量94。
- `star-orbit-emblem.svg`、`header-divider.svg`：先前制作的独立星轨徽记和页头分隔饰。
- `daily-serif.ttf`：Noto Serif SC，按日常主界面固定文案生成的本地子集；许可见 `OFL.txt`。用户输入及其他字符由设备字体回退显示。
- `sources.json`：人物／卡片原图路径、哈希及导出参数。

PNG原图保留在工作区，未重新生成或覆盖。网页素材总计约760KiB，不增加动画库；标题、按钮、描边、融合遮罩及环境动效均由组件与CSS实现。原黑狼、雪貂和羽毛仍保留在素材包，本轮不额外堆入主界面。

深色主界面独立使用 `background-dark.webp`（941×1672）：用户确认的新绘「月下窗畔」，无浅色图片输入，由原PNG无损导出WebP并验证逐像素RGB一致，来源／提示词／哈希见 `sources.json`。浅色图与两张人设卡素材保留；CSS仅对人格入口主界面选择夜景，独立相册仍使用通用主题底色。
