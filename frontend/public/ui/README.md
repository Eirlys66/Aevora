# 通用 UI 本地字体

Noto Sans SC Regular（正文／表单）与 Noto Serif SC Regular（标题）。主体字体从公开完整字体在本机按前端中文文案、标点与 ASCII 裁剪；少数字形补充的来源与方式单独记录如下。运行时只从本地加载，新增未覆盖文案回退系统字体。许可见 OFL-sans.txt / OFL.txt。

2026-11-15提示词页面扩充：正文字集930字符，标题字集930字符；分别保留原有全部856／856字符，并补齐提示词页面、内置要求和相关错误文案。使用同一Noto完整字体在本机裁剪，CSS字体URL附内容哈希以刷新旧缓存。背景仍复用已有 `/daily-home/background.webp`，无新生成式图像。

`sans.ttf` SHA256：`8764b7d222f0fa3daed514bad4b9c66c3b3806dad75cc58d51a53ebf628b09fe`。
`serif.ttf` SHA256：`9ff8b1c4fd540b3a73096d624ab0c096285603fe53b378bb822e43dd3ad17933`。

2026-11-21 Codex 工作区文案扩充：使用同一本机 Noto 完整字体；保留原字集与全部原字宽，补齐工作区、连接状态、停止与错误文案。正文／标题字集均为941字符；未引入运行时外部请求。

2026-11-21 Codex 后续补充：保留首版941字符与全部字宽，补齐模型选择、执行中补充、历史分页及错误分类文案；正文／标题各947字符。

2026-11-23 暗房信箱文案扩充：使用同一本机完整 Noto 字体（`/tmp/aevora-noto-*-full.ttf`）重裁，先读取现有子集 cmap 作为保底字集，再并入 `frontend/src/**/*.{tsx,ts,css}` 与 `index.html` 的全部字符；原字集与全部原字宽保留，未改字形轮廓。正文／标题各 **1030 字符**（原 947，补齐 83 个），新增 20 194／27 448 字节。CSS 字体 URL 的内容哈希同步更新（`?v=a77da6948c48`／`?v=0f9b23a76251`）。子集仍只在本机裁剪，未把字集发送外部，运行时无新增外部请求。**下列两条 SHA256 以本段为准，覆盖 2026-11-15 记录的值**：

`sans.ttf` SHA256：`a77da6948c48249366c9f4f7dfaf4e0bda1481806e53ec897fc6e65fe0bf26d6`。
`serif.ttf` SHA256：`0f9b23a7625154b85af3a10c179950a39621a78fce1bca97911b48b4a50ded2a`。

说明：本次并入的字符来自整份前端源码（含注释），因此比"只收界面文案"略宽；这是与 2026-11-15 起几轮一致的口径——宁可多带几个字，也不让新界面出现空字形。

2026-11-26 世界书面板文案扩充：使用同一本机完整 Noto 字体（`/tmp/aevora-noto-*-full.ttf`）重裁，先读取现有子集 cmap 作为保底字集，再并入 `frontend/src/**/*.{tsx,ts,css}` 与 `index.html` 的全部字符；原字集与全部原字宽保留。正文／标题各 **1046 字符**（原 1030，补齐 16 个可落字：`↑`、`习`、`匹`、`吗`、`很`、`惯`、`极`、`《》『』【】`、`！`、`～`），新增 2 920／3 572 字节。`⌕☾✦✧📄🖼` 六字 Noto Sans SC 本身无字形，仍按原口径回退系统字体。CSS 字体 URL 的内容哈希同步更新（`?v=6874d4750b9a`／`?v=ec97a34daa2d`）。子集仍只在本机裁剪，未把字集发送外部，运行时无新增外部请求。**下列两条 SHA256 以本段为准，覆盖 2026-11-23 记录的值**：

`sans.ttf` SHA256：`6874d4750b9a40a628f24b701a68320d60b87252cba06913374ddd54c8daf72d`。
`serif.ttf` SHA256：`ec97a34daa2dd3f25cbe8e84943b1694c450d3ab7439c4c968d0b50e21061fb1`。

2026-12-06 模型温度文案补字：截图核实主体字集不含 `借`、`承`、`温`。新增 `sampling-sans.ttf`（Noto Sans SC Regular，**2,472 字节**），CSS 用同字体族的 `unicode-range: U+501F, U+627F, U+6E29` 仅覆盖这三个字，原主体／标题字体字节和字宽保持不变。来源为 Google Fonts 公开 Noto Sans SC 三字子集（请求仅含这三个公开汉字，未发送源码、提示词、聊天或任何私有文案），许可沿用 `OFL-sans.txt`。运行时仍全部从本地加载。SHA256：`c218b0b40307c7c851311a142f8feb3718ce21ebe1a6d2527cc77a751696f08c`，CSS 内容哈希同步为 `?v=c218b0b40307`。

2026-12-10 记忆域与汇总文案补字：手机截图发现“兴趣与玩乐／生活与健康／彼此关系”等域名缺字。按本轮涉及的前端源码汉字与内置域名／说明取原子集合，扣除原主体字集后，为正文和标题各增加50个通用汉字（含原文件注释中的字）；Google Fonts仅收到去重后的单字集合，不含源码文本、聊天或人格记忆。新增Noto Sans SC／Noto Serif SC Regular公开子集，许可分别沿用OFL-sans.txt／OFL.txt；unicode-range只补缺字，原sans.ttf／serif.ttf和sampling-sans.ttf均不修改，运行时只加载本地文件。

`memory-sans.ttf`：15744字节，SHA256 `d69d3f4a017d6b58c262c2661b7a8e35d87b0eff0ce3f5d4a867ef951b9ae0f1`。来源 `https://fonts.gstatic.com/l/font?kit=k3kCo84MPvpLmixcA63oeAL7Iqp5IZJF9bmaG9_FnYxV_vU3ReCtSoWIk9sP1WG0pdvwNdfVQ8D3pxZs9D6ldcK0M5f6YCrMCuc5U5ljlpvkbUuZD2h_STDww1qn-LcjHh2rlYFiVUS9iusrt6gQe9DfonaWnxhlvaxtbf4sbCKmVkHX-R15O7DenAgEmjfdHiF8nQ7Md1LIPfTu0AajPSCfiupexIYmsqYB-V2Avf7kjIolKkuTfBA&skey=cf0bb10b5602fdc3&v=v41`。

`memory-serif.ttf`：20464字节，SHA256 `cfc3e6d5b9695ec6383e9aeccc687c1b03464b501ee7f2e79ea9a67c9e5ba3b8`。来源 `https://fonts.gstatic.com/l/font?kit=H4cyBXePl9DZ0Xe7gG9cyOj7uK2-n-D2rd4FY7SCqyWv6xzokZQTpfx4ZOdaMGYhhjDdR93CqPq9DHe7nqzVm2-JVaJV5xI_Pl_ZD07Zue_labNYU-w09SEeu7vu4DNZH4yG0fk83AzQ-82g-G-b96JNg5mDK9Q7CGS7E11cIOhmu3IpXGIUGmsQ5amSsOQ_oXvmDgkw7F7bGFqllDRKNedEvUaNruJ88gHvBKNXQbre6pXj0dPp_Eo2&skey=37fe335b8fd815cc&v=v36`。

补充字集：`乐亲休健兴友唯娱学家居康彻彼念抽撞旅朋末梗残气水波涉溃滴爱玩琐白百眠睡研社秘究粹纪绕赖趣逻遣闻音食饮`。下载的CSS、源地址与校验记录见宿主audit/20261210-notifications-implementation/font-source.json。

2026-12-13 温室花房与列车主题文案补字：上线前扫描确认本轮新增界面文案有 31 个汉字未入字集（温室花房／育苗架／冠层主株／黄铜羊皮纸等）。先读取现有五份子集 cmap 与前端源码取差集，向 Google Fonts subset API 仅发送去重后的 38 个公开字符（不含源码文本、聊天或任何私有文案），Noto Sans SC / Noto Serif SC Regular 各返回一份 TTF 补充子集。`extra-sans.ttf`：11088 字节，SHA256 `41f85704a95a6f59d814dabb3afe016a1b730c4b8ad09941e813312accec97ee`；`extra-serif.ttf`：14180 字节，SHA256 `3ebadf2e537e1886956f2258e6658314ebc87c01d24c63cbc554aa266c7865cb`。unicode-range 仅覆盖补字，原 sans.ttf／serif.ttf／sampling-sans.ttf／memory-* 均不修改，运行时只加载本地文件。`↳⌕▸▾☾✦✧` 与 🌱🌸 等 emoji Noto SC 本身无字形，按原口径回退系统字体。下载 CSS、源地址与校验记录见宿主 audit/20261213-font-glyphs/font-source.json。

2026-12-25 原子记忆卡片日期分组文案补字：扫描确认 `AtomicMemoryPanel.tsx` 新增日期分组星期文案缺少 2 字（`六`、`周`）。按同流程向 Google Fonts subset API 仅发送 `六周` 获取 Noto Sans SC / Noto Serif SC Regular 补充子集。`atomic-sans.ttf`：2124 字节，SHA256 `efcf7501bb1b4d95b07475ce062df1f412672a18d7b4eb1da83f651f7f6ffc85`；`atomic-serif.ttf`：2192 字节，SHA256 `bc4412aa1cab4f461f2bf709033ceeffed8b1112b25712be6d80dc2173f9ffad`。unicode-range 仅覆盖 `U+516D, U+5468`，原字体子集均不修改，运行时只加载本地文件。

### 2027-01-01 沿途书店

用 fontTools 4.69.1 在本地从 Google Fonts 的可变字体提取 Regular 400，补齐书店、导入、书架文案与首批书目所缺的字。保留已有字体，由 `Bookshop.css` 的 `unicode-range` 加载本地 WOFF2。两份字体均采用 [SIL Open Font License 1.1](OFL-sans.txt)，各自的版权声明如下。

- [Noto Sans SC](https://raw.githubusercontent.com/google/fonts/main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf) — (c) 2014-2021 Adobe (http://www.adobe.com/), with Reserved Font Name 'Source'. 原文件 SHA256 `a3041811a78c361b1de50f953c805e0244951c21c5bd412f7232ef0d899af0da`。子集 `bookshop-sans.woff2` 共 32 字，SHA256 `a2b10c7ef2c88fedfcba9563cd3267d1d4885a3b02a25881a68282ad6fef6ba0`。
- [Noto Serif SC](https://raw.githubusercontent.com/google/fonts/main/ofl/notoserifsc/NotoSerifSC%5Bwght%5D.ttf) — (c) 2017-2024 Adobe (http://www.adobe.com/). 原文件 SHA256 `050080d9255a86808f2945bffac582b31ef32bc36411ce29563b4961670c66f9`。子集 `bookshop-serif.woff2` 共 33 字，SHA256 `307d56d430a9c6db97611f17a2446169c50a30447a2704eba268db0b6e05864d`。
