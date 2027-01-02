# vps-stock-watch

一个面向多 VPS/IDC 商家的轻量监控器。Provider 只负责把站点转换成统一
`Product`；完整目录比较、JSON 状态、失败退避、Telegram 和 `/status` 都在核心层。

内置 NexKr、NewNB、DMIT、Blossom Host、BOILCLOUD、FACHOST、LeiKwanHost、利群汇聚、VMSILO、CloudIPLC 与 Misaka，
同时提供 CSS、XPath、Regex、JSONPath 规则，可用 YAML 接入结构简单的网站；复杂网站继续
增加 Python Provider。

## 已核实的数据源（更新至 2026-09-29）

### NexKr

实际检查了 [商城](https://nexkr.sh/app/shop)、入口 HTML、当前 Vite JavaScript bundle
以及浏览器所调用的接口。商城 HTML 只有 SPA 容器；`Shop` bundle 直接执行
`GET /api/v1/shop/groups`，所以主数据源采用公开 JSON：

`https://nexkr.sh/api/v1/shop/groups`

该接口当前返回：

- 分组：`id`、`slug`、`title`、`type`、区域和子分组；
- 商品：`id`、`slug`、`name`、`group_id`、`subgroup_id`、`zones`；
- `price_usd`、`price_cents`、`setup_fee_cents`、`cycle_months`；
- `in_stock`（只有布尔库存）、`limited`、说明文字；
- schema 支持 `cores`、`memory_mb`、`disk_gb`、`bandwidth_gb`，当前商品未必都提供。

当前接口不提供具体库存数量，因此 Provider 保留 `stock: null`，绝不把
`in_stock: false` 伪造成库存 0。商品规格优先读结构化字段；缺失时仅从说明中提取
明确写出的 CPU、RAM、磁盘、流量、带宽、IPv4/IPv6 文本。

完整 API 响应就是前端可访问的商品目录，新 ID 会自动进入基线比较。当前前端 bundle
没有发现第二个公开商品索引、GraphQL 或隐藏商品接口，因此无法声称能看到服务器从未
返回的草稿；但 API 返回的 TEST/Beta/Internal/测试商品不会被过滤。

### DMIT

**2026-11-10 起（用户）只盯特价机，不再加载常规目录。** 配置 `watch_pids` 后，每 30 分钟
开一个浏览器，依次打开各 PID 的 `cart.php?a=add&pid=<PID>`（间隔 `pid_spacing_seconds`，
同一会话只过一次 Cloudflare）。有货页会跳到 `a=confproduct`，`.product-title` 是商品名，
`select#inputBillingcycle` 是各周期价格；无货页只有 `Out of Stock`，没有商品名和价格
（价格沿用上次读到的）。只通知补货；有货但商品名不含 `keywords`（`a+b` 表示都要有）时
当作 PID 被挪给了别的商品，单独提醒一次，不算补货。DMIT 出 v2 时会换新 PID
（Victoria 178 → 205，LokMaChau 187 → 206）。弥敦道 Nathan 不公开卖，没有 PID。

快的信号是 TG 推送（2026-11-10 起，用户要求不轮询）：`fac_tg_watch` 用已登录的 TG 用户账号
同时收 `watch_channels` 里的 DMIT 频道（@dmitnews、@DMIT_INC_CN），新帖一到，
只要提到监控的特价机就转发，并把 `act.dmithost.net` 短链解析成 PID（重定向的 `Location`
里带 `pid=`），标出是否已在监控（`watched_pids_from: dmit` 直接读上面的 `watch_pids`）。
断线后每 10 分钟补一次漏掉的帖子。@DMITstock（交易/拼车/补货）不收（用户 11-10）：基本是网友
收/出交易帖，而且帖子到这个账号都是空消息。交易类频道如要再加，用单独一项配
`require_words` / `skip_words`。`tg_channel` provider（读 `t.me/s/<频道>` 公开网页）已停用，
留作 TG 登录失效时的后备。普通 HTTP 访问 dmit.io 一律是 Cloudflare 403，没有可用的 JSON 库存接口。

以下是常规目录模式（不配 `watch_pids` 时）的说明。

DMIT 当前仍是 WHMCS 商城。目录主源是：

`https://www.dmit.io/cart.php`

服务端 HTML 中每个 `.cart-products-box` 自带 `pid`，外层卡片带 `gid`；卡片包含
名称、美元价格、付款周期、CPU、RAM、存储、线路、IPv4/IPv6、流量与带宽。
`.none-stock` class 或 `Out of Stock` 文本表示无货；没有这两个信号的卡片表示可下单。
页面没有公开具体库存数字，所以同样使用 `stock: null`。

真实目录能一次发现多个 PID，而不是写死 PID 183。商品购买链接统一为
`cart.php?a=add&pid=<PID>`。对 `extra_pids` 中的少量已知/隐藏 PID，Provider 还会检查
下单页：`Out of Stock` 表示无货；`Product Configuration` 或 `Order Summary` 表示有货。
默认不做无限 PID 枚举，避免对商家产生大量无意义请求。

本机的普通 HTTP 请求当前会收到 Cloudflare 403，因此 `fetch_mode: auto` 先尝试
HTTP，遇到 403/429/挑战页才启动 Playwright。2026-09-07 的真实验证表明 DMIT 同时
拦截 Chromium headless 标识，但 Xvfb 中的 headed Chromium 能取得 HTTP 200 和完整目录；
因此示例配置使用 `browser_headless: false`，运行命令通过 `xvfb-run` 提供虚拟显示器。
若部署 IP 可直接取得正常 HTML，就完全不使用浏览器。2026-10-02 再次抓取页面网络记录：
92 个商品卡片都来自服务端渲染的主 document，额外 XHR 只有 Cloudflare challenge/RUM，
前端 Ajax 只处理配置价格和账户功能；仍未发现比目录 HTML 更稳定的公开 JSON/REST/GraphQL
库存接口。selector timeout 会做一次有界重试，其他错误留给调度器按类型记录和退避。

### Blossom Host

**2026-11-06 起停用**：用户要求移除 Blossom 监控，`config.yaml` 里 `enabled: false`。
Provider 代码、测试和下面的说明都保留；要恢复时改回 `enabled: true` 并重启服务即可
（state 里旧的 TG 间隔覆盖 `settings.provider_intervals.blossom` 会继续生效）。

真实检查了首页、`app.js`、浏览器打开 `#/buy/isp-xs` 时的 Fetch/XHR，以及购买页使用的
公开同源 JSON：

`https://blossomhost.us/api/catalog`

浏览器实际以 `GET /api/catalog` 获取购买目录；不需要 HTML selector 或 Playwright。
`plans` 是完整商品列表，每个对象提供稳定 `key`、名称、family、`offer_key`、location、
carrier、价格、规格、`in_stock`、`stock_count` 和 `availability_status`。Provider 使用
真实 `key` 作为 `product_id`，不写死 ISP 套餐，也不按显示名称合并。

Washington, DC 和 Seattle 是两个独立 `offer_key`，同名套餐也拥有不同 key。例如
Washington 的 `ISP-XS` 是 `isp-xs`，Seattle 的 `ISP-XS` 是 `isp-seattle-xs`，因此两地
分别建立库存对象。接口公开具体整数 `stock_count`，可检测任意库存数字变化，而不是只
检测有货/无货。

2026-09-14 的真实验证取得 42 个 plan：12 个 ISP（Washington 6、Seattle 6）和 30 个
裸金属商品；另有 1 个 `residential_inventory` beta offer。Provider 不过滤这个 beta
对象，因此共监控 43 个库存对象，其中 30 个有货。两个 ISP-XS 当时均为无货，
`stock_count` 均为 0。以上是点时快照，会随实时目录和库存变化。

Blossom 的 Telegram policy 使用 catalog 的机器分类 `plans[].family`，而不是商品名称或
SKU。`metal`（Bare metal）仍完整抓取、比较并写入 state，也继续计入 `/status`，但所有
变化都标记为静默，不发送 Telegram。其余 family（`isp` ISP Line 及独立的 residential
inventory）自 2026-10-22 起只在新品（NEW）和下架（REMOVED）时通知；补货、售罄、库存
数字、价格和名称变化照常写入 state，但不发送（`BlossomProvider.NOTIFY_CHANGE_TYPES`）。
是否静默只按 `family` 判断，不读取旧 state 里保存的 `notification_suppressed`，所以旧
快照中 ISP 商品的下架也会通知。需要再静默或恢复某一系列时，只需调整
`BlossomProvider.SILENT_NOTIFICATION_FAMILIES`。

### BOILCLOUD

**2026-11-07 起停用**：用户要求先关闭 BOILCLOUD 监控，准备重新设计，`config.yaml` 里
`enabled: false`。Provider 代码、测试和下面的说明都保留；要恢复时改回 `enabled: true` 并重启。
停用前查到的情况：`cart.php?gid=N` 对隐藏分组也会 302 到 `/store/<slug>`，gid 1–77 存在、
78 起跳回 `/store`；节日分组是 gid 44 `store/festive-offer`（“節日特別提供”，当时为空），
不在导航和 sitemap 里，旧 Provider 读不到。其他隐藏分组有 free、china-idc、windows、
customized-productst、residential-proxy、hong-kong-dedicated-diy、taiwan-c 和
hong-kong-zone1–49。`feeds/productsinfo.php?pid=N&get=name` 公开可用（隐藏商品也返回名称，
不存在返回 `Product ID Not Found`），当时最大 PID 为 528。

**BOILCLOUD 活动监控（2026-11-11 起，对齐 FACHOST 那一套）**：全目录扫描仍停用，改为两部分。
BOIL 的节日款以往都在 TG 频道发链接：隐藏分组 `festive-offer` 里的商品（2025 618/国庆盲盒、
2025 圣诞 HKT、2026 马年 HiNet），或隐藏 zone 分组里的新 PID（圣诞 zone38 777、
婚礼 zone30/14）；周年庆加黑五在 11 月底（2024-11-27、2025-11-29）。

**2026-11-11 起静音**（用户：有抢购程序就够了）：照常运行，只为唤醒抢购程序；`notify_only_events: [sale_category]` 只留活动分类开放/关闭这一条推送（隐藏链接的提前提醒），商品卡的库存、价格、新品等变化都不再推送，由抢购程序自己报告。

1. `boilcloud_sale` Provider 每 100 秒（2026-12-18 起；12-07 起是 150 秒，原来 300 秒）请求一次 `https://cloud.boil.network/store/festive-offer`。
   - **探寻组**（2026-12-07 起，用户定）：不走抢购线路。`probe_exits` 三个出口（AWS HK :1086、BestVM HK 年付 :1087、
     2026-12-18 起加上 BestVM HK 标准 :1088）轮流各查一轮，所以页面每 100 秒查一次（以前两台、2.5 分钟），每个 IP
     还是 5 分钟一次（`probe_exit_gap_seconds: 290`）；新 PID 的 feed 改成每 9 轮查一次，仍是约 15 分钟。出口失败
     （超时：10 分钟后再试；403/Cloudflare 验证：60 分钟）就由 `probe_standby` 后备池里按顺序第一台能用的顶上，
     坏了、恢复了都发 TG（消息里写现在谁在轮班、后备还剩几台）。后备池（2026-12-14 起，用户定）= 全部 Akari 机器
     （BestVM + DataWave，12-18 起不含已在轮班的 BestVM HK 标准），近的在前：DataWave HK2 :1094、BestVM TW :1096、DataWave TW :1095、
     BestVM JP B :1097、BestVM SG :1098、BestVM US :1099、BestVM DE :1100。探寻出口走 IPv4 还是 IPv6 都可以
     （只有抢购线路要求 IPv4）。每轮先检查本机各隧道端口（不发 BOIL 请求），没在监听的直接跳过，断满 10 分钟发 TG
     （`probe_tunnel_alert_seconds`），恢复再发一次；ssh 重连的二十几秒不报。只剩一个出口时改成 5 分钟一次（跳过的
     那轮不发请求，沿用上一轮结果）；全部不通就不查了，只靠 BOIL 的 TG 频道。**探寻组永远不用抢购线路**（TCS
     SeedNet 等，用户 2026-12-14：当天那些 IP 留给抢购），也不从本机直连。BOIL 自己报错（5xx 等）不算出口的错。
     隧道是 newbox104 上的 `deploy/boil-probe-*.service`（ssh -D，key `id_ed25519_boil_probe` 在对方
     authorized_keys 里限定只能转发到 `cloud.boil.network:443`，对方机器上不放程序；host key 从 fleet 会话里读出来
     钉在 known_hosts；这些机器的 fail2ban `ignoreip` 都加了 newbox104 的 IPv4 和 IPv6 /64，那边是 aggressive +
     永久封，`ssh-keyscan` 一下就会被封）。
     活动页不需要登录，也不经过 Cloudflare 验证（验证只挂在 cart.php 上），纯 HTTP 就能读。
   - 分组本身记成伪商品 `category:festive-offer`：空分组（“不包含任何可見的產品”）为未开放，
     出现商品卡时推送“活动分类已开放”，并写明该分组是否已出现在商城侧栏菜单里（出现才算公开）。
   - 分组里的每张商品卡（真实 PID、价格、付款周期、`N 可用` 库存）都当商品监控；补货、售罄、
     库存、价格全部通知，不套用旧 Provider 的 SeedNet/年付过滤。
   - 每 6 轮（15 分钟；轮距 300 秒时是每 3 轮）用公开的 `feeds/productsinfo.php` 探测最高 PID 之上的 2 个 PID（起点
     `feed_start_pid: 528`）；新 PID 记成 `pid:<N>`，读一次 4 个付款周期价格，按“隐藏新品”推送一次。
   - （2026-11-11 至 11-24）每 2 轮还读 3 个公开台湾分组，只保留 SeedNet 卡（`watch_groups`）。2026-11-24
     用户确认活动款一定在活动页，已从配置里去掉，代码保留。
   - 每个请求间隔 5 秒；403/429/challenge 不重试，直接走失败退避。平时每天约 480 个请求。
   - festive-offer 有商品，会写触发文件唤醒 BOIL 抢购程序（见下面
     “BOIL 抢购程序”）；隐藏的 festive-offer 只通知，等公开后才下单。
2. TG 转发并入 `watcher.fac_tg_watch`（同一个 TG 会话、同一个服务），配置在
   `fac_tg_watch.relays`：公告频道 `@BoilsHomelabChannel`（每条都转发，含维护通知）和聊天群
   「Boil不是Boli的家裡雲」`@BoilsHomelab`（含 `cloud.boil.network` 链接的消息，或 BOIL 官方账号
   发的带活动关键词的消息）。这个群一天约 800 条消息，有 44 个社区管理员和机器人
   （2026-11-11 读最近 4000 条：普通群友 0 条商城链接，管理员关键词命中 8 条，全是闲聊和机器人日报），
   所以“管理员”只算 `staff_usernames`：@zby88zby（Boil）、@BoilCloud、客服 @McDonalds_Boil、
   @mafumafu_i。频道帖或这几个官方账号发的 BOIL 链接会唤醒 BOIL 抢购程序。

BOILCLOUD 当前使用 WHMCS 服务端商城 HTML，不使用 Playwright。普通 HTTP 请求就能在
`div.tt-single-product[id^="product"]` 商品卡片中取得真实 PID、名称、价格、付款周期、
整数库存、规格和商品链接。浏览器 Network 验证只看到语言包 JSON 和统计请求，没有
商品 catalog XHR；`/api` 是受 IP 限制的 WHMCS 管理 API，不是公开 catalog API。

每轮从首页导航、WHMCS 分类侧栏和 `sitemap.xml` 三路自动发现 `/store/<slug>`，取并集后
顺序遍历，并继续从每个分类页发现新分类。商品以卡片 `id="product<PID>"` 中的真实 PID
为唯一 ID，跨分类重复 PID 会合并分类元数据，不按名称或页面顺序去重。Telegram 商品
链接使用稳定的 `cart.php?a=add&pid=<PID>`。

2026-09-20 的真实完整扫描自动发现 11 个公开分类路由，其中 1 个旧路由重定向到 NAT，
得到 10 个唯一分类页面、52 个唯一 PID。10 个有货、42 个无货，52 个商品全部取得整数
库存；6 个商品来自仍在站点导航中、但不在当前 WHMCS 分类侧栏和 sitemap 中的 3 个旧
分类。扫描使用同一 HTTP Session、13 个顺序请求，约 15 秒完成；点时结果会随商城变化。

首页、商城入口、sitemap 或任何已发现分类只要发生 HTTP、超时或解析失败，整轮就失败；
旧 BOILCLOUD state 保持不动，因此不会把分类临时失败误报为大量商品下架。只有所有分类
都完整成功后才会提交 snapshot 并允许 `removed_product`。每轮约 13 个请求，间隔为 600 秒，运行时仍可
通过 Telegram 输入 10 秒–24 小时之间的任意间隔（如 `90`、`10m`、`2h`）并原样持久化。

2026-10-18 起，BOILCLOUD 的补货、售罄和库存数字变化暂停发送 Telegram（仍照常写入 state，
`/status`、`/stock` 不受影响），只有两类商品例外：SeedNet 线路（名称、分类名或商品说明含
SeedNet，不分大小写，`Seed Net` 也算）和年付商品（卡片付款周期为年繳/annually，或名称、
分类名、说明含“年付/年繳”，“半年付”不算）。每个台湾分类的标题都写着
“HiNet/SeedNet/Kbro/…”，所以分类标题不参与判断，否则所有 HiNet 商品都会被算进去。新品、
下架和价格变化照常通知。分类卡片只显示一个付款周期，月付和年付并存的商品只有下单页才看得到
年付选项；Provider 不打开下单页，这种商品要靠名称或说明里的“年付”才能识别。恢复全部库存
通知时删除 `BoilcloudProvider.should_notify`，调整例外范围改 `STOCK_ALERT_TEXT`。

### FACHOST

**2026-11-07 起停用**：用户要求关闭 FACHOST 页面监控，`config.yaml` 里 `enabled: false`。
Provider 代码、测试和下面的说明都保留；要恢复时改回 `enabled: true` 并重启服务即可。
停用前查到的情况：隐藏分类的分类页返回 404，但其中商品的直接链接照样能下单（例如
`/products/custom/tw-mobiledata/checkout`，Product 14 / Category 10）；公开分类只有 ID
1/12/13，Paymenter 没有按 ID 列商品的公开接口，隐藏商品无法从外部枚举。2025 双 11 是公告页
加 8 折码 `HKTHAAPY1`；2025 黑五是单独的隐藏商品“Seednet-VDS-1 Black Friday 2025”
（$28.49），链接应在官方 Telegram 群里发布。售罄商品的 checkout 会 302 跳走，看不到年付等
付款周期选项。

**FACHOST 活动监控（2026-11-07 起）**：分两部分。

**2026-11-11 起静音**（用户：有抢购程序就够了）：照常运行，只为唤醒抢购程序；`notify_only_events: [sale_category]` 只留活动分类开放/关闭这一条推送（隐藏链接的提前提醒），商品卡的库存、价格、新品等变化都不再推送，由抢购程序自己报告。

1. `fachost_sale` Provider 每 300 秒请求一次
   `https://fachost.cloud/products/special-regulations`。2025 黑五和 2026 一周年庆
   （SeedNet/HiNet 月付/季付/年付）都从这个隐藏分类卖，平时返回 404。
   - 分类本身记成一个伪商品 `category:special-regulations`；404 → 能打开时推送“活动分类已开放”。
   - 分类开放时，每张商品卡都当作商品监控；有货商品再打开 checkout，把 `select#plan_id` 的
     付款周期（如 `年付 - $246,99`）存进 `pricing`。售罄后 checkout 会跳走，这时沿用上次读到的
     周期，不当作价格变化。
   - 遇到 403/429/challenge 不重试，直接走失败退避。
2. `watcher.fac_tg_watch`（`deploy/fac-tg-watch.service`，独立服务）用已登录的 TG 用户会话
   读公告频道 `@fachost_cloud` 和聊天群「Fachost💪躺平每一天」，由 watcher bot 把副本发到
   `TELEGRAM_CHAT_ID`。
   - Telegram 是推送的，没有轮询间隔；每 10 分钟补读一次频道，补上断线期间漏掉的帖子。
   - 频道：每条新帖都转发；改了文字的编辑也转发。
   - 群：转发含 `fachost.cloud` 链接的消息，以及群管理员（真人，或 `fac_*` 机器人）发的带活动
     关键词的消息；频道自动转发进群的帖子跳过。
   - 唤醒抢购程序的只有频道帖或群管理员消息里的 FAC 链接；只有关键词、或普通群友发的链接只转发。
   - 只读：不发言、不点按钮、不标已读。
   - 其他商家按同样规则转发时加在 `relays` 里（2026-11-11 起有 BOIL，见 BOILCLOUD 一节）。
     FAC 的进度仍存在 `relay_state.json` 顶层，其他商家存在 `relays.<名称>` 下。
   - `topic_groups`（2026-11-26 起有利群聊天群 @leikwanhostchat）：按话题读群，只通知、不唤醒抢购。
     `staff_ids`（群主 Amazing Not、销售 霖磐chin、关联频道）发的带活动词或「会聚」的消息马上转发；
     其他群友提到「会聚/汇聚/荟聚」的消息（附被回复的那句）攒起来，每 2 小时发一份摘要
     （攒满 30 条提前发）。每条命中同时追加到 `data/tg/leikwan_topic.jsonl`；待发摘要存在
     `relay_state.json` 的 `topic_groups` 下，重启不丢。群打不开只记日志，不影响 FAC。
   - 会话文件、`user.env`（api_id/api_hash/手机号）、`login.py`、`relay_state.json` 都在
     `data/tg/`（0600，不进 git）。
   - 登录失效时推送“登录已失效”并以退出码 3 停止，systemd 不会无限重启。重新登录：
     `cd data/tg && ../../.venv/bin/python login.py send-code`，再执行
     `login.py sign-in <验证码>`；开了两步验证的话，再执行 `login.py password` 并从 stdin 输入密码。

FACHOST 官方主站和公开商城位于 `https://fachost.cloud/`，使用 Paymenter + Livewire，
不是 WHMCS。公开商品分类使用 `https://fachost.cloud/products/<category-slug>`，购物车为
`https://fachost.cloud/cart`，可购买商品的直接结账路径为
`/products/<category-slug>/<product-slug>/checkout`。

站点的 `/api/v1/admin/products` 和 `/api/v1/admin/categories` 是需要认证的管理 API；没有
发现可用的公开 catalog REST/GraphQL 接口。商品分类页本身已经服务端渲染完整目录，
因此 Provider 直接使用普通 HTTP HTML，不需要 Chromium，也不调用登录后的 Dashboard。

每轮先从官网导航自动发现 `/products/<category-slug>`，再遍历分类页，并继续从每个分类
页面发现新增分类。分类页 `wire:name="products"` 的 Livewire snapshot 提供真实 Paymenter
`Product` 数据库 ID 和 `Category` ID；Provider 将真实 Product ID 作为稳定唯一键，再按
同一顺序与服务端商品卡严格配对。ID 数量、商品卡数量、分类导航或 snapshot 结构不一致
都会使整轮失败，旧 state 保持不动，不会误报批量下架。

库存卡片显示 `N available` 时保存具体整数；若页面只给 `Available` 或 `Sold out`，则仅
保存布尔状态，不猜测库存数字。名称、价格、付款周期、CPU、内存、磁盘、带宽、流量、
IPv4/IPv6、分类、地区、详情页与直接结账页都从公开 HTML 取得。首次成功只建立 FACHOST
baseline；每轮约 5 个请求，扫描间隔为 300 秒，可从 Telegram 的独立 Provider 菜单修改并持久化。

2026-09-27 的真实完整扫描从当前商城导航自动发现 5 个公开分类和 16 个可见商品；另有
搜索索引仍能发现、当前可直接公开结账但不在商城导航中的 Hinet-VDS-Lite（真实 Product
ID 22）。该 checkout 作为可维护的 `extra_product_urls` 补充入口监控，404 时按商品真正
消失处理，其他请求或解析错误仍使整轮失败。合计 17 个唯一 Product ID：1 个可下单、
16 个售罄，均未公开具体库存数字。完整扫描使用 7 个普通 HTTP GET（首页、5 个分类页和
1 个补充 checkout），约 4–5 秒完成，无重复 Product ID、无公开测试商品，也无需
Chromium。这些数量是点时快照。

### LeiKwanHost

LeiKwanHost 的 `buy.leikwanhost.com` 是 WHMCS 服务端渲染商城。公开站点没有可用的
catalog JSON/API；`cart.php` 会跳转到默认商品组，每个分类页的侧栏和分类下拉框都提供
完整公开分类导航，商品卡直接提供真实 `product<PID>`、价格、付款周期以及精确
`N Available` 或布尔售罄/可订购状态。Provider 通过普通 HTTP 自动遍历全部分类并按 PID
去重，不需要 Chromium。

每次完整扫描会校验所有分类页仍包含入口页发现的分类导航，并设置生产环境分类数/商品数
安全下限；任一分类失败、导航残缺、布局异常或总量明显异常都会让整轮失败，旧 state 保持
不变。正常目录商品统一保存 `metadata.discovery.hidden=false`；当前 sitemap/robots 均不存在，
搜索索引只发现一个已 302 到当前 `hiternet` 的旧分类别名，没有发现额外可购买的隐藏商品。
商城扫描和商品购买链接固定使用官网的 CNY 货币编号 `2`，链接格式为
`cart.php?a=add&pid=<PID>&currency=2`，不会跟随新会话回落到默认 HKD。首次成功只建立静默 baseline，
每轮约 14 个请求，扫描间隔为 600 秒。

### 利群汇聚

利群汇聚位于 `https://v3.leikwanhost.com/`，是独立的 LeiKwan Bridge PHP 门户，不是
`buy.leikwanhost.com` 的 WHMCS 商城。Provider 使用独立的 `liqunhuiju` namespace，绝不
与 LeiKwanHost PID 合并。公开首页当前可正常访问，具有稳定的
`body.pg-public.bridge-home-page`、`.public-shell`、登录与知识库入口；但没有公开商城链接或
商品容器，`robots.txt`、`sitemap.xml`、`store` 和 `cart.php` 当前均不存在。

因此当前首页被确认是完整可识别、但没有公开商品的合法空目录：首次扫描会建立
`products=0` 的静默 baseline，之后仍按 60 秒默认间隔持续检查。HTTP 200 但品牌、页面结构
或必要入口缺失时会判为 incomplete catalog。若旧 state 已有商品，而新页面只剩无目录的
landing page，也会拒绝空快照并保留旧 state；只有明确的完整 catalog 空标记才允许从
N 个商品变成 0 并产生正常下架变化。当前扫描只需 1 个普通 HTTP GET，不需要 Chromium。

2026-10-28 起按用户要求在 `config.yaml` 中 `enabled: false` 停用：该门户一直没有公开商品，
LeiKwan 库存由 `leikwanhost` 扫描覆盖。代码保留，需要时改回 `enabled: true` 即可。

### VMSILO

VMSILO 位于 `https://portal.vmsilo.com/`，使用 WHMCS。2026-10-08 之后站点从 ShufyTheme
换成自定义 `bestvm` 主题：分类侧栏和 `standard__cart__Nproducts` 计数标记都已消失，
分类改为 `.bv-group-tabs` 中的 `/cart.php?gid=<N>`（会重定向到 `/store/<category>`），
商品卡为 `.bv-plan-grid > article.bv-plan#product<PID>`。没有发现公开 catalog JSON/API；
Provider 以普通 HTTP 读取 `/store` 的分类标签，再逐个打开其余分类，不启动 Chromium，
也不调用购物车 AJAX。首页现在直接重定向到商店，不再单独抓取；隐藏分类可通过
`extra_category_urls` 配置。

商品卡没有公开 WHMCS 数字 PID，购物车中的 `i=0/1/...` 又是会话内索引，不能作为 ID；
Provider 因此使用公开商品 URL 中稳定的 product slug，并以 `vmsilo:<slug>` 保存。购买链接
保留网站给出的 `/store/<category>/<product-slug>`，不猜测 PID URL。若页面公开精确
`N Available` 就保存整数，否则只依据可订购/售罄按钮保存布尔状态，绝不伪造库存 1。
售罄卡片若不再给出下单链接，会沿用本进程已学到的 PID→slug 映射保持同一 ID。

2026-09-27 的真实扫描发现 2 个侧栏分类：IEPL 有 6 个商品，socks5 以模板计数明确返回
0 个商品；6 个商品当前全部可订购，均只提供布尔库存，没有具体库存数字。首页旧 `cn2`
入口会重定向到 IEPL 并被去重；robots、sitemap 与搜索结果没有发现额外可购买的隐藏商品。
2026-10-14 新主题下的真实扫描：IEPL（gid=2）6 个商品与旧 slug、价格、规格完全一致，
socks5（gid=11）新增 3 个一次性 ¥0.00 商品，完整扫描只需 2 个 HTTP GET，默认间隔 120 秒。
分类标签少于 `minimum_categories`、某分类页标签不完整或高亮的不是所请求分类、缺少
`bv-products-head` 布局、请求失败都会拒绝整轮 snapshot，避免误报批量下架。

**踩坑（2026-10-22）：socks5 的 ¥0.00 只是卡片底价。** 用户登录后看到代理已有价格，
监控却一直记 ¥0.00、从未提醒。原因是 Provider 只读分类卡片，没打开下单页。实际情况
（未登录即可看到，全部公开）：

- 下单页 `/store/socks5/<slug>` 由 `qqdlproxy` 模块渲染，页面内嵌
  `<script id="qqdl-order-config">` JSON，列出子类型、时长、国家、城市、数量字段；
- 价格要用表单字段 POST `cart.php?a=confproduct&calctotal=true` 实时计算，商品行价格
  随时长/数量变化，各配置项本身显示 ¥0.00。当时测得：动态住宅 ¥45/GB（1–300 GB，
  流量不过期）；静态住宅 7 天 ¥45、30 天 ¥90、360 天 ¥810；静态机房 30 天 ¥67.5、
  360 天 ¥607.5；
- 能否下单看两处：变体上的 `purchasePaused`（当时只有动态“Unlimited traffic
  bandwidth”为 true），以及 POST `/modules/servers/qqdlproxy/stock.php`
  （`pid` + `token` + 当前 configoption）返回的 `status`/`allowed`
  （`available`/`scarce` 可下单，`unavailable` 不可）；
- 分类名一直叫“socks5-开发中禁止购买”，但上述开关和库存接口都已放行，分类名不能
  作为是否开卖的依据。分类名变化本身也不在通知范围内。

**现在的做法：** 卡片价格为 0 的商品，Provider 会用独立会话（打开商品页会把它放进
会话购物车，共用会话会越堆越多）以 `?language=chinese` 打开下单页，按每个子类型 ×
每个时长、数量 1、第一个国家、“国家内随机”城市逐档调用 `calctotal`，结果写入
`pricing`（如 `普通住宅 IP · 7 天`、`不限时流量 · 1 GB`），最低一档作为 `price`。
`purchasePaused` 的子类型不计价，记入 `metadata.order_page.paused`；全部暂停时商品记为
无货。实测国家和城市不影响价格，数量按倍数计算。下单页结构不认识、某档算不出价格
都会拒绝整轮 snapshot。完整计价约 25 个请求、15 秒，因此按
`order_page_refresh_seconds`（配置为 1800 秒）缓存，卡片价格变化时立即重算。新品和价格
变化通知会按网站顺序列出每一档价格。

库存接口只返回 `available`/`scarce`/`unavailable` 三种状态，不给具体数量；逐国家查询
需要几百个请求，目前不监控地区库存。

### CloudIPLC（云际互联）

**2026-11-07 起停用**：用户要求移除 CloudIPLC 监控，`config.yaml` 里 `enabled: false`。
Provider 代码、测试和下面的说明都保留；要恢复时改回 `enabled: true` 并重启服务即可。
停用前查到的情况：Wayback 存档显示 159“IPLC TY-NAT 9周年”最早 2025-11-09、160
“IPLC TY-NAT 双12活动款”最早 2025-12-11，都是去年的活动号，此后没有新建 PID；而 2026
双十一的 pid 125 是 2019 年就存在的旧号改名重开，所以只探测更大 PID 会漏掉这种改名复用的
活动链接，恢复时要考虑定期复查旧号名称。

2026-11-02 接入。`https://www.cloudiplc.com/` 是 WHMCS + NeWorld-New 订购模板，前面套了
腾讯 EdgeOne。卖泉州 CN2 VPS、沪日 IPLC NAT（上海 BGP → 东京 NTT+BBIX）、沪日/深港
IPLC 独服，以及日本、香港、洛杉矶、大陆独服。

- **分类页**（`cart.php`、`cart.php?gid=N`）普通 HTTP 就能拿到，每个 `a.pt__row` 是一个
  商品，PID 来自 `cart.php?a=add&pid=N`；表头决定 CPU/内存/硬盘/地址/流量/带宽列，
  `.pt__remark` 里有“线路/备注”。分组从页面里所有 `cart.php?gid=N` 链接发现，**包括
  HTML 注释里的**（顶部菜单里 VDS `gid=8` 被注释掉了，当前是空组，空组提示“产品组不包含
  任何可见的产品”是合法空目录）。2026-11-02：7 个分组、20 个 PID。
- **列表价不是月付价**：VPS/NAT 行显示 `￥84.17/月(按年)`，是年付折算；下单页才是真实
  月付。IPLC TY-NAT Rev2-1 实际为 `￥19.99/月` 基础价 + 必选流量档（100GB ¥70 起，
  0.70 元/G）+ ¥100 初装费，默认首付 ¥189.99。`price` 仍存列表价，下单页每个付款周期的
  `data-billing` 存进 `pricing`，默认首付存 `metadata.order_page.total`。
- **库存只在下单页**：列表不显示库存。`cart.php?a=add&pid=N` 有货时 302 到
  `a=confproduct`；缺货时是 WHMCS 的“缺货 / 目前该项目缺货，所以订购已被暂停”页
  （2026-11-02 洛杉矶 pid 30/42 就是这样）。但这个地址被 EdgeOne 的 JS cookie 校验挡住
  （`EO_Bot_Ssid` / `__tst_status`），普通 HTTP 只能拿到校验脚本，所以下单页用隔离进程
  里的 Chromium（xvfb 有头模式）打开，结果缓存 `order_page_refresh_seconds`（7200 秒）；
  新出现的 PID 在第一次看到的那轮就检查。浏览器检查失败时保留上次结果，
  `order_page_retry_seconds`（1800 秒）内不重试，绝不因此报售罄；认不出的页面记 warning
  并保留上次结果。隔离扫描全局串行，避免和 DMIT 的 Chromium 同时占内存。
- **频率**：分类页每 300 秒一轮，约 7 个请求，请求之间 `request_spacing_seconds: 5`，
  约 2k 请求/天；下单页每 2 小时约 20 个页面，也是 5 秒间隔，一轮约 4 分钟。遇到 403/429
  或 EdgeOne 校验页立即失败、不在本轮重试，由调度器退避（最长 3600 秒）。
- 首页还有两个不在任何分组里的老链接（pid 27“洛杉矶A”、pid 5“俄罗斯”），目前没有监控。
- **活动直链商品**：促销款（如 2026-11 双十一 pid 125“IPLC TY-NAT 限时限量”）不挂在任何
  分组、首页或公告里，只以 `cart.php?a=add&pid=N` 直链发在别处，分类扫描永远发现不了。
  把它写进 `direct_products`（`pid` + 固定的 `name`/`category`），它就跟普通 PID 一样每
  2 小时用 Chromium 查下单页，不多发分类请求。名称和分类取自配置，售罄或未检查时也不变；
  `price` 是下单页默认首付（含必选流量档），`billing_cycle` 是默认付款周期，只在前后两次都
  有货时才推送价格变化。pid 125 在 2026-11-03：半年 ¥59.99 / 年 ¥99.99 基础价，必选流量
  200GB 半年 ¥720（500GB ¥2100、1000G ¥4500），无初装费，默认首付 ¥779.99/半年。
  活动结束后从配置里删掉即可（会发一条“下架”）。

- **2026-11-06 起只报新品和隐藏链接**（`notify_only_new: true`）：分类里出现新 PID、或者 feed
  探到不在任何分组里的新 PID，才推送；补货、售罄、价格、名称、下架都只写 state 不推送。库存
  不再需要，所以 Chromium 下单页检查关掉了（`order_page_check: false`，代码保留）。
- **隐藏链接**：公开 feed `feeds/productsinfo.php?pid=N&get=name` 没被 EdgeOne 拦，对任意 PID
  返回 `document.write('名称')`，不存在返回 `Product ID Not Found`（2026-11-06 验证，pid 125
  双十一直链也能查到）。每 `hidden_probe_every_rounds`（3）轮 = 15 分钟，探测历史最大 PID
  之上 `hidden_probe_ahead`（3）个号（WHMCS PID 只增不减；最大值存 state 的
  `high_water_pid`）。查到名称、但分类里没有的 PID 记为隐藏链接（`category: 隐藏链接`、
  `metadata.hidden_direct_link`），推送“🕵️ 发现隐藏新品”，之后一直留在快照里（重启后从 state
  恢复）；它以后挂进分组就按普通商品处理。feed 被 403/429/校验页拦时整轮失败、走退避；回复
  格式不对只停掉本轮探测，不影响分类扫描。约 2.3k 请求/天。
- 2026-11-06 一次性查过 100–170 之间分类里没有的 PID（5 秒一个）：最大 PID 是 160，161–170
  都不存在。大多是停运或旧款（如 120–123 “[已停运] IPLC SH-NAT”、148/150–153 往年节日限量
  “[停运] HK-CMI KVM …”）。也有没标停运的未上架号：131 徐州高防独服、132–137 HK-CMI KVM、
  139 “USA-laxA KVM 限量活动”、140/141 HK-CN2 AntiDDOS VDS、144 CN-XZ BGP VDS、146 泉州
  高防独服、149 上海电信 CN2 独服、154/155 CN-QZ CN2 50M/100M、159 “IPLC TY-NAT 9周年”、
  **160 “IPLC TY-NAT 双12活动款”**（像是提前建好的双十二直链）。feed 只给名称，看不出能不能
  下单。`hidden_probe_baseline_pid: 160` 让这些老号不当新品报，探测从 161 开始。

### HighEndNetwork（HEN）

**2026-11-11 起停用**：用户要求停掉 HighEnd 监控，`config.yaml` 里 `enabled: false`。代码、测试和下面的说明都保留；要恢复时改回 `enabled: true` 并重启。

`billing.highendnetwork.com` 是 WHMCS 站点，套在 Cloudflare 后面。`/store/...` 和 `cart.php`
对所有机房 IP 都返回 “Just a moment” 交互式 Turnstile 挑战（Playwright Chromium 自动点勾选框
也会循环，换 HiNet 家宽出口也一样）。

**库存走 `index.php?rp=/store/...`**：Cloudflare 规则只拦 `/store` 路径，WHMCS 的非伪静态写法
`index.php?rp=/store/promotion` 是同一个页面，普通 HTTP 直接 200（2026-11-06 发现）。分类页每个
商品有 `<span id="product<PID>-name">` 和 `N Available`（PID 就是 id 里的数字），下单按钮是
`/store/<分类>/<slug>`。隐藏的活动直链（不在分类里，如 pid 20 Matcha）用
`index.php?rp=/store/promotion/tpe-seednet-matcha`、不跟随跳转：302 到 `cart.php?a=confproduct`
= 有货（顺手清掉会话 cookie，免得购物车越积越多），200 且含 “Out of Stock” = 无货，其它回复整轮作废。

**目录走公开 feed** `feeds/productsinfo.php?pid=N&get=name|price|description`（也没被挑战）：
对任意 PID 返回 `document.write('...')`，不存在返回 `Product ID Not Found`，隐藏商品和只发直链的
活动款也能查到，所以新 PID 往往比活动链接公布还早。价格按付款周期分别查，不提供的周期返回
`$-1.00 USD`，只有 USD。

Provider（`type: highend`），2026-11-06 用户定的规则：

- 每轮 120 秒：读 `store_pages`（台湾家宽 + 促销两个分类）和 `direct_links`（Matcha），3 个请求。
  分类页上出现 feed 还没见过的 PID 当轮就加进目录（查价格规格）并推送新品。
- 每 `feed_every_rounds`（5）轮 = 10 分钟跑一次 feed：轮流复查 `sweep_batch`（2）个 PID 名称
  （用来发现下架）；探测历史最大 PID 之上 `probe_ahead`（2）个号；给一个关注商品刷新
  四个付款周期价格（按上次查价时间轮换，偶数轮优先还没价格的；第一次还读 `description` 取规格）。
  共 8 个请求。合计约 3.3k 请求/天，间隔 5 秒。
- **通知（2026-11-06 22:50 用户改为只看 Seednet）**：`watch_keywords: [seednet]` +
  `watched_only: true`，新 PID、PID 下架、商品上架到或撤出所监控的分类页（`fields == ["listing"]`）、
  价格、库存（有货/无货/数量）、改名——**全部只推名称含 Seednet 的**，其它产品一律不推。
  feed 复查名称也只轮 Seednet 和认不出地区的名称（如 `test`，活动款可能从它改名而来），
  非 Seednet 的新 PID 不查价格。（去掉 `watched_only` 就回到“新品/下架全推、价格库存只推关键词”。）
- 首次运行从 pid 1 往上只查名称，连续 `discovery_misses`（40）个空号就停，作为基线不推送。
  上线后第一轮只是给目录补上库存，不推“上架”。
- 一个 PID 连续两次查不到才算下架；任何请求失败、挑战页或回复格式不对就整轮作废，不改缓存。
  403/429/挑战页不重试，由调度器退避（最长 3600 秒）并发“监控异常”。
- 目录通过 `restore_state` 从 state.json 恢复（含 `high_water_pid`）。基线后第一次补上价格不推，
  已经查过但没价格的商品（未开卖的活动款）开价时会推。

**备用方案（`rp` 路由被堵时）**：newbox104 `/root/hen-stealth`（2026-11-28 从开发机搬来）有 Camoufox（反检测 Firefox，
`TMPDIR`/`HOME` 指到该目录）。出口走 `ssh -D` 到妙妙屋 5 号机（HiNet 家宽），点一次 Turnstile
通过率约 2/3。通过后的 `cf_clearance` 有效期 1 年，但绑定 IP 和 UA，5 号机是动态 IP。
生产机是 Debian 11，跑不了 Camoufox。

### TCSCloud

**2026-11-11 起停用**：用户要求停掉 TCSCloud 监控，`config.yaml` 里 `enabled: false`。代码、测试和下面的说明都保留；要恢复时改回 `enabled: true` 并重启。

2026-11-06 接入。`https://billing.tcscloud.net/` 是 WHMCS 标准 `standard_cart` 模板，nginx 直出，
**没有 Cloudflare / 挑战页**。只卖台北机房 VPS（HiNet / SeedNet / APTG 家宽动态/固定 IP，
以及 Taipei Premium/ECO 机房款），全部算台湾区（`focus_regions: [TW]`；名称里出现 HK/JP/SG/US
等字样才会被归到别的地区并忽略）。需要实名 KYC。

- **分类页带真实库存**：侧栏列出 4 个分类（`taiwan-vps-dynamic`、`taiwan-vps-fixed`、
  `taipei-premium`、`taipei-eco`），每轮全部读取，新分类会自动加入。卡片 `div.product#productN`
  里的 `.qty` 是 `N 可用`（0 也照样显示），`.price` 是起价，`從開始` 表示有多个付款周期，
  描述是 `CPU | 2 vCore` 这种行。Taipei Premium 没开库存跟踪，没有 `.qty`；Taipei ECO 当前是
  “產品群組不包含任何可見的產品”，属正常空分类。2026-11-06：DH2-HINET-1000M（pid 110）9 台、
  FH2-HINET-2000M（115）1 台，其余家宽款都是 0。
- **下单页**（`cart.php?a=add&pid=N`，每次用新的 WHMCS session，不往同一个购物车里堆）：
  有货 → `a=confproduct`，付款周期下拉框是“`12 個月價格 - $50.00 USD`”，这是**按月折算**价，
  不是总价；没有可选项的商品（TPE-P Lite）直接进 `a=view` 购物车，也算有货；缺货 →
  该商品自己的店面地址 `/store/<分组>/<商品>` 上显示“缺貨中”；**已下架（retired）** → 跳回店面
  首页分类。`stock_source: order_page` 的商品（没库存数的 Premium、未上架商品）每 1800 秒查一次，
  retired 的每 6 小时查一次（复活会推送“补货”），有库存数的只在有货时每 6 小时查一次各周期价格。
- **隐藏商品 / 活动直链**：和 HighEnd 一样，`feeds/productsinfo.php?pid=N&get=name|price|description`
  公开，隐藏商品也有名字。2026-11-06 慢扫 pid 1–170（5 秒一个，约 14 分钟）：店面 10 个
  （108–112、114–117），另有 26 个不在店面：
  - 已下架 20 个：24（TCP-BBR Managed Service）、81–87、95–107（老款 HINET/SEEDNET/TFN/APTG 等）。
  - 还能下单但不在店面 6 个，当时全部缺货：113 `DT1-TFN-20M DYN`、119 `DA1-APTG-40M DYN`
    （都属于动态分组但隐藏）、
    89 TWNIC IP 租用、90 独服/托管（都在固定 IP 分组里隐藏），以及隐藏分组 **`legacy`** 里的
    88 `HINET-FIX-600M`、94 `KBT-FIX-2.5G`（都是 $120/月）。`/store/legacy` 直接打开就有卡片和库存数。
  - 缺货页地址会暴露分组名；不在侧栏里的分组（如 `legacy`）自动记为隐藏分组，之后每轮跟普通
    分类一起读（`extra_categories` 可以手动加）。隐藏分组打不开或被删掉就丢弃，不影响整轮。
  - 每 `feed_every_rounds`（3）轮：探测历史最大 PID 之上 `probe_ahead`（2）个号 + 一个远端号，
    再复查一个未上架商品的名称（连续两次查不到才算下架）。新 PID 当轮就查下单页，没下架的再从 feed
    读一次价格和描述，所以缺货的活动款推送里也有价格和规格。首次运行从 `feed_start_pid`（80）
    往上走到店面最大 PID 之后连续 20 个空号，并把所有下单页查一遍作为基线。
  - `ignore_pids: [24, 89, 90]`：不是 VPS 的附加服务，不监控。
- **现在只查 SeedNet，其他一律不查（2026-11-06 22:4x 用户要求，`watched_only: true`）**：只读
  `categories: [taiwan-vps-dynamic, taiwan-vps-fixed]` 两个分类页（SeedNet 只在这两个里），
  快照里只留 SeedNet（在售 111 DS1-SEEDNET-300M、112 FS1-SEEDNET-600M，已下架 81/87/95/105/106）。
  SeedNet 的上新、下架、店面上下架、补货、售罄、库存数、改价（卡片起价每 5 分钟，各周期 feed
  总价每小时）、改名、规格/描述变化全部推送；其他运营商的商品连新品和下架也不推、不查下单页
  （`watch_new_pids: false`）。feed 探测仍每 2 轮看一次新 PID，只为发现**新的 SeedNet**（含只发
  直链的活动款）；非 SeedNet 的 PID 只记在内部名单里，不会被当成新品。约 1.5k 请求/天。
  下面几条是这之前的过程记录。
- **只盯 SeedNet（2026-11-06 用户要求）**：`stock_watch_keywords: [seednet, seed-, fet-, -fet]`
  （SeedNet 即遠傳 FET，在名称、描述或店面链接里匹配）。只有这些商品推送补货/售罄/库存数/改价/
  改名，也只有它们查下单页（在售的 111 DS1-SEEDNET-300M、112 FS1-SEEDNET-600M，以及 retired 的
  81/87/95/105/106 每小时看一眼是否复活）。HiNet/APTG/TFN/KBT/Premium 等不再查下单页、
  这类变化也不推送；分类卡片上的库存数是顺带拿到的，`/stock` 里照样能看。**新 PID（不管是什么）、
  下架、以及店面上架/下架**（已知 PID 出现在店面菜单分类里，或离开店面但还在 feed 里 →
  “🛒 商品上架到店面” / “📤 商品从店面下架”）对所有商品都推送；新 PID 当轮查一次下单页和 feed
  价格，推送里有状态和价格。`read_hidden_groups: false`：`legacy` 里只有 HiNet/KBT，不再每轮读，
  88/94 改由 feed 跟踪。
- **提前准备的活动直链**：WHMCS 的活动款要先建商品才有链接，所以一建好 feed 就能查到。
  2026-11-06 21:40 复查：pid 1–170 全部对过，最大 119，公告页“目前沒有公告”，**没有活动款**；
  只有 113 `DT1-TFN-20M DYN`、119 `DA1-APTG-40M DYN`（都是 $24.99/月、1C/1–1.5G/10G、
  40Mbps，藏在动态分组里、缺货），像是准备上线的新线路，不是促销。基线之后新出现的 PID
  （`watch_new_pids: true`，不管哪家运营商；直接出现在店面的也算）推送标题是
  “🕵️ 发现隐藏新品（未上架，可能是提前准备的活动直链）”，带 `cart.php?a=add&pid=N` 直链和 feed
  价格，并且之后每轮（5 分钟）查下单页，开卖时推“补货”。下单页的“12 個月價格”是按月
  折算价，所以未上架商品的 `price` 以 feed 总价为准，开卖时不会多推一条“改价”。
- **SeedNet 的任何变化都推（2026-11-06 用户要求）**：在售 SeedNet 的库存数和起价来自分类卡片，
  **每 5 分钟**；各付款周期价格每小时从 feed 读一次总价（`feed_price_seconds: 3600`，缺货也能读，
  2026-11-06 DS1 = 月 $19.99 / 年 $199.99），任何一档变了推“改价”；规格、分类、描述改动推
  “📝 商品信息变化”（`ChangeType.DETAILS`）。下单页的周期下拉框是按月折算价，不再存进 `pricing`。
- **113 / 119 是什么**（2026-11-06 查）：feed 不给创建时间。WHMCS 的 PID 只增不减，113 夹在
  112 FS1-SEEDNET 和 114 FH1-HINET 之间，119 在 117 DH HINET CUSTOMIZE 之后、是目前最大号；
  Wayback 快照里 Taipei Premium 2026-01-24 已有 109、2026-02-10 还只有 109、2026-04-04 已有 116，
  所以 113 建于 109 之后、2026-04-04 之前；119 晚于 116，大约 2026-02 之后（没有更精确的日期）。两个都是 1 vCore / 1–1.5G / 10G SSD / 40Mbps 动态 IP
  $24.99/月，库存跟踪开着且为 0（下单页“缺貨中”），从没上过店面。
- **频率**：每 300 秒一轮，请求之间 5 秒。每轮 4 个分类页；feed 探测每 2 轮（`feed_every_rounds`）；
  SeedNet feed 价格每小时、retired SeedNet 下单页每小时、新出现的隐藏 PID 下单页每轮
  （每轮最多 `order_check_batch` 2 个），合计约 2k 请求/天。
  403/429/挑战页立即失败、不在本轮重试，由调度器退避（最长 3600 秒）；任何请求失败整轮作废，
  不改缓存。状态（`high_water_pid`、未上架名单、隐藏分组）存在 state.json 的 `tcscloud` 下，
  重启通过 `restore_state` 恢复，不会重扫。
- 推送：新品、补货、售罄、库存数变化（`stock_count_alerts: true`，嫌吵可以关）、改价、改名、下架。
  隐藏分组和未上架商品在 `/stock` 里归入“隐藏库存”。

### Misaka

Misaka 的控制台是 Vite SPA；前端 API client 公开调用
`GET /api/mc2/regions` 和 `GET /api/mc2/regions/<region-slug>/plans`。Provider 直接使用这两个
JSON 接口，不抓取渲染后的 UI，也不需要 Chromium。地区使用 API 的 `slug`、`id` 和
`country_code`，套餐使用真实数字 `id`，最终唯一键为
`misaka:<region-slug>:<plan-id>`，不会把不同地区的同名 Size 合并。

监控分成两层：所有公开地区和 Plan 都进入 Global Catalog baseline，用于发现新地区和
全球新品；只有配置中的 `focus_regions: [HK, TW, JP]` 保存并比较完整库存、三种付款周期
价格、可选促销字段和下架。非重点地区仍保留轻量 catalog Product，但使用
`catalog_only=true` 和 `available=null`，所以不会产生补货、售罄、库存、价格、折扣或下架
通知，也不会出现在 `/stock`。港台日的 `available=false` Plan 绝不丢弃。

2026-11-14 起（用户要求）`focus_regions` 改为地区 slug
`[HKG12, NRT04, TPE01, SIN03, LAX02, SEA02]`（条目也可以写国家代码），并开启
`lowest_tier_only: true`：每个重点地区按 `routing_profile`（Premium / Premium Plus）分组，
只有每组月付最便宜的一档保留库存并推送补货、售罄、改价；同地区其它 Plan 降为
catalog-only。每组当前最低档存在 state 的 `lowest_tiers`，最低档换成别的 Plan、地区
新增或失去一条线路时推送一次“最低档换了机型”；首次开启只建 baseline，不推送。
配置里的 slug 找不到时整轮扫描报错（不会悄悄漏监控）。同日用户又要求
`focus_regions_only: true`：只拉地区列表和这 6 个地区的 Plan（每轮 7 个请求），其它地区
不再记录，新地区、非最低档新品都不推送；间隔改为 1800 秒（约 340 请求/天，比原来全目录
每 2 小时约 520 还少）。

2026-09-29 实测为 42 个地区、361 个地区 Plan；港台日共 50 个 Plan，其中 37 个有货、
13 个无货。API 当前只提供 `available` 与 `unavailable_reason=out_of_stock`，没有具体库存
数字，因此 `stock=null`。价格字段为 `price_monthly`、`price_semiannual` 和
`price_annual`，币种为 USD；当前 schema 没有原价、折扣或 promotion 字段，也没有正在
进行的促销。完整扫描 43 个普通 GET，约 2.6–2.8 秒，间隔为 7200 秒（2 小时，用户确认
Misaka 库存很少变化）。2026-10-22 起
`app.misaka.io` 对机房 IP（含浏览器）返回 Vercel `x-vercel-mitigated: deny`，家庭宽带
可正常访问；此前 60 秒一轮、每天约 6 万请求，已降到每天约 500。2026-10-28 起库存扫描和
Route Watch 都改走 Cloudflare 上的 `https://api.misaka.io/mc2`（同一份 JSON，未被封），
`app.misaka.io` 仍只用于给用户的购买链接。

Misaka Route Watch 与库存扫描完全独立，默认每 7200 秒（2 小时）使用
[Misaka 官方 Looking Glass](https://misaka.ping.sx/) 的公开 WebSocket MTR，从香港、台湾、
日本各自最高的已标注线路等级（当前均为 Premium Plus）主动测向广东电信、联通、移动
三个固定 IPv4 目标。节点来自官方 probe directory，并与 `/api/mc2/regions` 的 speedtest
地址交叉匹配；IPv6 只发现并保存，第一版不测量、不通知。线路状态单独原子写入
`data/route_state.json`，不会与库存 state 互相覆盖。

线路比较使用 Team Cymru DNS 查询得到的 ASN、组织和 prefix，并缓存结果；fingerprint 只取
去重后的 ASN 序列，因此单个超时、接口 IP、同 ASN 内 hop 数或 RTT 抖动不会触发通知。
首次成功只建立静默 baseline；新路径必须连续两轮相同才确认，单次 candidate 恢复
baseline 会被丢弃。2026-10-18 起，只有变化前或变化后的路径经过三网精品网络（半程、全程
都算）时，确认的变化才发 Telegram：电信 CN2（AS4809，GIA 和 GT 都算）、电信 CTG
（AS23764）、联通 9929（AS9929）、联通 10099（AS10099，CUG）、移动 CMIN2（AS58807）。精品
网络不变、只是中间 transit 改变也会通知；消息里的“精品线路”一行显示变化前后的精品网络。只
经过普通线路的变化照常更新 baseline，只写一条 INFO 日志；移动 CMI（AS58453）按普通线路处理。
CN2 GIA 和 CN2 GT 的 ASN 路径相同，不区分，两者互换也不会被识别为变化。精品网络清单在
`route_watch.PREMIUM_NETWORKS`。LG、目标可达性、schema 或 ASN 覆盖率失败时保留旧 baseline，并把已取得
的 raw attempt 仅作为诊断状态保存。Route scheduler 自带防重入和失败退避，不阻塞库存线程。
`/status` 显示 Route Watch 健康信息，并提供“Misaka 当前线路”只读按钮；点击只读 state，
不会立即发起 traceroute。

**失败提醒（2026-12-07 起，用户）**：以前失败只写日志。2026-12-05 12:07 起 Misaka 把台湾 Premium Plus
的测速 IPv4 从 `45.150.242.130` 换成 `.97`，ping.sx 测试点 232 还是 `.130`，核对不过，整轮失败了两天半都没人知道。现在：
- 测试点 IP 和官网测速 IP 不一样、但在同一个 /24（`subnet_fallback_prefix`）：照样从这个测试点测，发一条 TG
  「先用旧测试点测」，线路变化消息和 `/status` 线路页里的 Test IPv4 后面注明“和官网测速 IP 不一致，同一网段”。
  ping.sx 换到官网 IP 后自动改测新的，再发一条 TG（用户 2026-12-07：同一网段就是同一条线换了机器）。
  这种旧测试点测不了（2026-12-07 台湾 232：ping.sx 立刻回 `F`，任务失败，大概 `.130` 已经下线）就只跳过这个地区，
  不连累其他地区；收到 `F` 立刻算失败，不再干等 120 秒。
- 连同一网段都不是（或没有带等级的测试点、解析不了等）：只跳过这个地区并发一条 TG，其他地区照常测；对上了自动恢复
  并再发一条。跳过期间 `/status` 的线路页里这个地区标着“暂停检测”，显示的是暂停前的结果。
- 整轮连续失败 `failure_alert_after`（默认 3）轮发一条 TG（每次故障只发一次，按 2 小时一轮约 4 小时），
  恢复时再发一条。12-03 那种 Cymru DNS 超时连失败两轮又自己好了，不会报。

### NewNB Cloud

[nnb.ltd](https://nnb.ltd/dashboard/create) 是 Nuxt SPA，下单页调用公开的
`GET https://api.nnb.ltd/api/v1/nodes`（无需登录）。NewNB 不卖固定套餐：每个节点有资源
上下限、按单位计价的月费和若干网卡（NIC），每个 NIC 有自己的月费和流量。Provider 为每个
「节点 + 主网卡」生成一个 Product，价格取全部资源最低时的起步价（`base + NIC 月费`，
计价公式照搬站点 bundle）。接口没有库存数字，`stock=null`；节点 `orderable=true` 且
`status=active` 视为有货，售罄时节点被关闭或下架。两次活动之间 NewNB 会把节点全部撤掉，
接口返回 `{"code":200,"data":{"items":[]}}`（2026-11-28）：这算正常快照，旧节点报「下架」，
下次上架的节点报「上新」；只有 `code` 不是 200 的空列表才算抓取失败。一次 GET 约 0.7 秒、
6 KB，间隔 5 分钟。

`python -m watcher.nnb_autobuy` 是一次性的抢购程序：每 5 秒拉一次节点列表，发现名称/分组/
说明/网卡含关键词（默认 `港`、`HK`）且有移动入口（CM）的可下单节点后，按最低配置下单。
余额够就 `POST /user/services` 直接扣款开通；不够就 `POST /user/services/checkout` 创建
支付订单并把链接发到 Telegram（付款后才开通，不占库存）。移动入口要求账号已完成 KYC，并且
需要白名单地区（默认 `100000` 不确定地区）。账号来自环境变量 `NNB_USERNAME` /
`NNB_PASSWORD`，登录没有验证码，token 保存在 `data/nnb_token.txt`；成功后写
`data/nnb_autobuy_done.json` 并退出，之后不会再买。

参考结构：[NOAFF Restock Monitor](https://github.com/cshaizhihao/noaff-restock-monitor)
的通用规则、WHMCS 和商品去重思想，以及
[近期 DMIT 页面解析样例](https://github.com/Ra2fSt/dmit-monitor)。本项目代码为独立实现。

### 真实联网验证（2026-09-07，点时结果）

- NexKr API 用时约 0.56 秒，返回 3 个唯一商品 ID（1、22、23），均为有货，均不提供
  库存数字。
- DMIT 普通 HTTP 与 headless Chromium 均收到 Cloudflare 403；Xvfb 中的 headed
  Chromium 返回 HTTP 200，取得约 1.61 MB HTML 和 81 个商品卡片。
- DMIT Provider 实际解析 81 个唯一 PID：18 个有货、63 个无货、0 个提供库存数字；
  地区分布为 Los Angeles 48、Hong Kong 18、Tokyo 15。
- 下单页交叉检查 PID 253 得到 `Out of Stock`，PID 265 进入可配置流程，两者都与目录
  卡片状态一致。
- 使用真实 `config.yaml` 跑完整双 Provider 首次基线成功：NexKr 3、DMIT 81，两个
  Provider 均无错误，且首次基线产生 0 个变化和 0 个通知。

这些数量和状态会随商家实时库存变化；它们是验证时快照，不是写死在代码里的期望值。

## 工作方式

每个成功抓取都必须是完整目录；只有 Provider 能以明确 schema 证明的合法空目录才允许
返回 0 商品。首次成功只建立基线，不通知已有商品。之后以
`provider + product_id` 为唯一键比较：

- 新 ID：新品；名称含测试关键词时附加“疑似测试商品”，但不丢弃；
- `available false → true`：补货；`true → false`：售罄；
- 两次都提供数字且数值变化：库存变化；
- 价格、付款周期或名称变化：相应通知；
- 上一份完整目录中存在、当前完整目录消失：商品下架。

### 接入或排查站点：必须点到下单页

列表页/分类页上的价格和状态不可信，接入新站点、新分类，或者用户说“网站上新了但没
收到通知”时，都要逐个商品点进下单/配置页，一直走到“继续/加入购物车”按钮前，确认：

- 真实价格从哪里来：卡片价、`configoption` 加价、还是页面 JS/AJAX 实时计算；
- 有哪些时长、地区、子类型、数量/流量档位，各自价格多少；
- 能不能下单由谁决定：按钮 disabled、`purchasePaused` 一类开关、库存查询接口，
  还是分类名里的“禁止购买”字样；
- 每个站点的下单页都不一样（NexKr 的 zone 级库存、VMSILO socks5 的配置项算价），
  不能套用上一个站点的结论。

只扫列表页漏掉过 VMSILO socks5 的真实价格（见下方 VMSILO 小节）。

HTTP/解析失败只更新 Provider 错误和退避计数，不覆盖旧商品快照，也不会制造“全部
下架”。连续失败从 Provider 的 `failure_retry_seconds`（未配置时使用正常间隔）开始指数
退避，最高由 `max_backoff_seconds` 控制。DMIT 当前为 30、60、120、240、300 秒封顶。

统一模型示例：

```json
{
  "provider": "nexkr",
  "product_id": "1",
  "name": "KT-IPv4-1C2G",
  "category": "VDS",
  "region": "KR · KT / Zone 3",
  "price": "$38.00 USD",
  "billing_cycle": "1 month",
  "stock": null,
  "available": true,
  "url": "https://nexkr.sh/app/buy/kt-ipv4-1c2g",
  "specs": {"cpu": "1 dedicated vCPU", "ram": "2 GB"}
}
```

## 安装与启动

需要 Python 3.9+：

```bash
cd /root/projects/vps-stock-watch/vps-stock-watch
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
PLAYWRIGHT_BROWSERS_PATH="$PWD/.playwright-browsers" \
  .venv/bin/playwright install --with-deps chromium
cp .env.example .env
```

在 `.env` 填写 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`，不要提交真实 token。
随后启动：

```bash
PLAYWRIGHT_BROWSERS_PATH="$PWD/.playwright-browsers" \
  xvfb-run -a .venv/bin/python -m watcher.app --config config.yaml
```

只抓取一次并建立/更新本地基线但不调用 Telegram：

```bash
PLAYWRIGHT_BROWSERS_PATH="$PWD/.playwright-browsers" \
  xvfb-run -a .venv/bin/python -m watcher.app --config config.yaml --once --no-notify
```

默认全局间隔 60 秒；`POLL_INTERVAL_SECONDS` 可覆盖全局默认，Provider 自己的
`interval_seconds` 优先。DMIT 当前为 60 秒，以降低两分钟内短补货完全漏掉的概率；
不要设置成 10 秒等高频值，以免对商城和 Cloudflare 造成不必要压力。

**请求量原则（2026-10-22）：** 每轮只发 1 个请求的商家（NexKr、NewNB、DMIT、Blossom）
保持 60 秒；每轮要翻多页的商家放慢到每天约 2 千请求以内（BOILCLOUD、
LeiKwanHost 600 秒，FACHOST 300 秒，Misaka 库存 1800 秒（只扫 6 个地区）、Route Watch 7200 秒，VMSILO 下单页计价缓存 1800 秒）。
新增商家或改间隔时先算“每轮请求数 × 每天轮数”。Misaka 曾以每天约 6 万请求运行，
之后被 Vercel 防火墙拒绝。

**掉线通知：** 某商家连续失败至少 3 次且距上次成功超过 `outage_alert_after_seconds`
（默认 3600 秒）时，发一次“⚠️ 监控异常”；之后第一次成功发“✅ 监控已恢复”。
同一次故障只通知一次，状态记在 Provider 的 `outage_alerted_at`。

## Telegram

Bot 使用标准 `sendMessage` 发通知，用 `getUpdates` 接收 `/status`、`/stock` 和 `/autobuy`。
启动时通过 `setMyCommands` 注册：

- `/status`：查看监控状态；
- `/stock`：查询当前可购买库存；
- `/autobuy`：查看抢购程序（也可在 `/status` 点“🛒 抢购程序”）。

`/status` 显示
Provider 数量、各 Provider 最近检查/成功时间、商品数、有货数、累计新品/通知数和最近
错误，并附带“⏱ 设置扫描间隔”按钮。该按钮使用 inline callback，不新增 `/interval`
等文字命令。一个 token 不应同时由另一个 getUpdates 消费者或 webhook 使用。

`/stock` 只读取最近成功扫描写入的 JSON state，不调用 Provider、不发起商城请求，也不
启动 Chromium。首页按当前 state 实时显示九个 Provider 的可购买数量；进入 Provider 后
按 state 中保存的真实分类列出全部当前可购买商品。每行只显示名称、价格/周期和直达
链接；长目录会自动拆成连续消息，优先在分类之间拆分，只有最后一条消息提供返回按钮。
刷新只重新读取磁盘 state。

商品的正常/隐藏属性来自 `metadata.discovery`，不按名称猜测：catalog/API/官网导航发现的
商品标记为“正常库存”，`extra_product_urls`、`extra_pids` 等补充入口标记为“隐藏库存”。
隐藏库存统一放在正常库存之后。Blossom 的 Metal `notification_suppressed` 只控制主动
通知，不影响 `/stock`，只要当前有货仍按正常库存显示。FACHOST Product 22 因来自
`extra_product_urls`，当前有货时显示为隐藏库存。

可购买筛选仍严格使用正整数库存或 `available=true`，不会把布尔库存伪造成具体数量。
最近成功时间超过当前 Provider 扫描间隔两倍时会提示数据可能过期，但仍
保留最后一次成功库存。命令消息和每一次 callback 都重新校验管理员 chat 与 sender。

扫描间隔菜单显示全部九个 Provider 的当前有效间隔。管理员选择商家后
直接输入间隔：纯数字或 `s` 结尾为秒，`m` 为分钟，`h` 为小时，可组合（`1h30m`），也接受
`30分钟`、`2小时`；允许范围 10 秒–24 小时，输入 `17` 原样保存为 17 秒，没有预设按钮或取整。
状态、菜单和设置结果都按“2 小时 / 10 分钟 / 45 秒”显示。只有 `.env` 中 `TELEGRAM_CHAT_ID` 对应的私聊用户同时匹配 callback 发送者
和消息 chat 时才可以修改，直接发送数字也不能绕过权限。

运行时覆盖值原子保存在已忽略的 `data/state.json` 内：
`settings.provider_intervals.<provider>`。设置成功后只重排目标 Provider 的下一次检查，
无需重启；服务或 VPS 重启后继续使用最后保存的值。未设置覆盖值时使用 `config.yaml`
中该 Provider 的 `interval_seconds`。Telegram 覆盖值优先于 `config.yaml`，所以在
`config.yaml` 改某个商家的间隔时，要同时删掉它的覆盖值，否则 TG 设置的旧值继续生效。调度器按 Provider 保存独立 deadline，并且同一个
Provider 完成当前抓取后才安排下一轮，不会堆积重入任务或多个 Chromium。

抢购程序（`watcher.nexkr_autobuy`、`watcher.nnb_autobuy`）是独立进程，各自每 30 秒以及
状态变化时原子写入 `data/autobuy/<name>.json`（目标、轮询间隔、当前库存状态、结果）。
主 Bot 读取这些文件：心跳超过 `max(30, 轮询间隔) × 3 + 30` 秒未更新显示为“进程未运行”。
目录可用 `autobuy_status_dir` 配置。

每个仍在运行的抢购程序都有“▶️ 启动 / ⏹ 停止”和“⏱ 间隔”按钮。Bot 只写
`data/autobuy/<name>.control`（`paused`、`interval`），抢购程序每轮重新读取：停止后进程
继续存活但不发任何请求（不登录、不拉目录）；间隔可输入 2–3600 秒，下一轮生效。抢到后
程序不再退出，而是自动停止并记录结果；之后再点启动会先要求确认（会再买一台并扣款），
确认后旧的 `*_done.json` 改名归档，重新开始抢购。

```dotenv
TELEGRAM_BOT_TOKEN=123456789:replace_me
TELEGRAM_CHAT_ID=123456789
```

## 抢购程序：重新开抢与踩过的坑

**所有抢购程序通用的规矩和经验见 [docs/autobuy-lessons.md](docs/autobuy-lessons.md)**（只买已公开的链接、公开后等 3–5 秒、测试只用公开正价商品等），写新程序或重新开抢前先读。
过 Cloudflare 和保持登录有两种做法：FAC 全程用浏览器（Turnstile 挂在登录、结账上），BOIL 用浏览器拿 `cf_clearance`、下单走纯 HTTP（验证挂在整页上）。怎么选、各自的前提见那份文档 §4a；夜间暂停（`quiet_hours`，台湾时间 00:05–09:05）见 §4b。

**状态通知（2026-11-29 起，用户）**：BOIL / FAC 抢购程序每次启动、以及每天夜间暂停结束（09:05）查完登录后，发一条 TG：
「✅ 已启动/夜间暂停结束，一切正常」或「⚠️ …没通过」，列出查了什么（BOIL：Cloudflare 通行证 + 登录；FAC：登录）和现在在做什么。
启动时正好在夜间暂停里就先报一句「夜间暂停中」，09:05 再报结果。只查登录，**启动后从不下测试单、也不取消订单**（测试单只在手动跑 `--dry-run-url` / `--test-url` 时才有）。

**休眠（2026-12-30 起，用户）**：DMIT 和 FAC 抢购程序也跟 BOIL 一样 `dormant: true`，不再每 6 小时查登录（DMIT 那次检查在马年线上一直卡在 Cloudflare 的验证循环里）。启动时只发一条「已启动（休眠）」。
DMIT 平时完全不登录，只有探寻组（不登录）在查；探寻组 / 监控 / TG 发现有货时才登录、下单（DMIT 补货限时不限量，多半分钟无所谓）。
FAC 平时不访问网站：白天每 6 小时只从浏览器配置里读「记住我」的到期时间（不发请求），快到期 48 小时内（或读不到）才去重新登录；TG 链接唤醒时照常先登录再抢。
想单独测一次 DMIT 登录：`python -m watcher.dmit_autobuy --check-login --report`（结果发 TG）。

两个抢购程序都只为一次活动写的，抢完后服务和账号凭据都已清理，代码保留下来供下次复用。

**重新开抢**：账号写进 `data/<站点>_account.env`（`chmod 600`；NexKr 用
`NEXKR_EMAIL`/`NEXKR_PASSWORD`，NewNB 用 `NNB_USERNAME`/`NNB_PASSWORD`）。
如果旧的 `*_done.json` 还在，先改名归档，否则程序不会再买。然后用临时 unit 启动：
它不会随重启自动恢复，活动结束后 `systemctl stop` 就会消失。

```bash
cd /root/projects/vps-stock-watch/vps-stock-watch
systemd-run --unit nexkr-autobuy --working-directory "$PWD" \
  -p EnvironmentFile="$PWD/.env" -p EnvironmentFile="$PWD/data/nexkr_account.env" \
  -p MemoryMax=600M -p Restart=on-failure -p RestartSec=1min \
  /usr/bin/xvfb-run -a "$PWD/.venv/bin/python" -m watcher.nexkr_autobuy \
  --slug <商品 slug> --interval 5 --code <优惠码>
# NewNB 不需要浏览器：
#   … -m watcher.nnb_autobuy --interval 5   （MemoryMax=300M，不用 xvfb-run）
```

正式开抢前先用 `--dry-run` 跑一轮；NexKr 可先用 `--login-only` 确认能登录。
抢完后 `systemctl stop <unit>`，删除 `data/<站点>_account.env` 和 cookie/token 文件。

**NexKr 的坑（2026 国庆活动）**

- 登录有 reCAPTCHA v3，只能用 Playwright 起有界面的 Chromium 登录，所以要套 `xvfb-run`。
  下单和用余额付款不需要验证码。
- 程序自动登录会把用户自己在网站上的登录挤掉。凡是需要用户去网站上操作（付款失败、
  余额不足、有货时掉登录），程序都会创建 `data/nexkr_manual_login` 并停止自动登录；
  用户处理完后删掉这个文件就会恢复。
- 目录里会出现 `in_stock: true`，但所有区都在 `zone_sold_out` 里。最早把售罄区过滤掉后
  没有区可选，下单不带区，返回 400“请选择区域”；后来改成也去售罄区下单，每 5 秒一次，
  两天里打出了约 1.17 万个 409。现在只在没标售罄的区下单；全部售罄时只看目录、
  不调用下单接口。每轮重新读取区域，所以商品换区也能跟上。
- 优惠码只要有一个被拒，整单就会失败（400 `coupon_rejected`）。所以缺货期间每 10 分钟
  用 `/orders/quote` 预检一次，丢掉被拒的码；下单时如果还是 `coupon_rejected`，
  就去掉优惠码重下。SMSVERIFYFEE 和 WELCOME@NEXKR 当时可以叠加。
- 下单后余额不足时保留订单，并发 Telegram 让用户手动付款。
- Telegram 写的 `data/autobuy/<name>.control` 里的 `interval` 会覆盖命令行的 `--interval`。

**NewNB 的坑（2026-10 沪港 CM 上架）**

- 登录没有验证码。移动入口要求账号已完成 KYC，还要选白名单地区（默认 `100000`
  不确定地区）。
- 余额不够时只能创建支付订单；付款前不开通，也不占库存，所以要提前充好余额。
- 刚上架时买到的那台是管理员测试，几分钟后被终止退款；后来在 Telegram 里重新启动才
  真正买到。抢到后要去面板确认服务没有被终止。
- CM 入口从海外 SSH 连不上，开通后要在国内测试登录。

**FAC（FACHOST）抢购程序（2026-11-08 起）**

`watcher.fac_autobuy`（`deploy/fac-autobuy.service`）自己不轮询网站，靠上面两路 FAC 监控唤醒：

- `fac_tg_watch` 转发的消息里，**频道帖或群管理员发的消息带 FAC 链接**，才往
  `data/autobuy/fac_triggers/` 写一个触发文件（2026-11-11 用户要求：只有关键词没链接的消息、
  普通群友发的链接只转发通知，不唤醒抢购——群里平常聊天常碰到活动词，20 秒太密）；`fachost_sale` 发现 `special-regulations`
  能打开时也写一个。
- 抢购程序取走触发文件，把里面的链接“武装” 6 小时：前 30 分钟每 20 秒查一次，之后每 60 秒
  （TG `/autobuy` 里改的间隔优先）。公告页、首页这类不是商品的 FAC 链接，
  武装 `special-regulations`。没有武装的链接时不开浏览器，只每 6 小时检查一次登录。
- **不买还没公开的隐藏链接**（用户要求）：链接在 TG（频道或群）发出来就算公开；只被网站监控
  看到的页面（比如 `special-regulations` 从 404 变成能打开），要等它出现在商城菜单里才算公开，
  在那之前只每 2 分钟看一次首页菜单，不会登录去打开它（通知照发）。公开后至少满 4 秒才下单（用户定的 3–5 秒；太长会被别人抢走），从“可能刚公开的那一刻”算起：TG 发出来就是已经公开了，马上下单；菜单检查发现已公开，一般也已经公开了一阵（上次检查在 2 分钟前），马上下单；只有上一次检查（当时还没公开）不到 4 秒前，才补足剩下的秒数。
- 只买一台：名称含 `seednet`、不含单独的 `nat` 一词，付款周期按下面的规则（2026-11-28 用户定，
  和 BOIL 的 SeedNet 规则一样），今日总价 ≤ `max_total`（现为 $300）：
  - **只有年付**的款（有年付，没有月/季/半年付，也没有认不出的周期）最优先，买它最便宜的年付，
    只受总价上限限制。
  - 有多个周期的款：最便宜的周期折合每月 ≤ `any_cycle_month`（$28.5）才买，买折合最便宜的那个
    周期（一样便宜取长的）。每月价 = 今日总价（含设定费）÷ 周期月数。正价补货一般 $38–55/月，不买。
  - 周期从选项名认（`月付/季付/半年付/年付/兩年付/三年付`、`Monthly … Triennially`、`12個月` 等）；
    认不出的选项不买。两年、三年付只在多周期规则里参与比较（总价一般也过不了 $300）。
  - 分类页上有好几款符合的：先读完每款的下单页，按“只有年付优先，其次折合每月最便宜”排序，
    从最好的开始下单，买不到再试下一款；某次结账没回应时先查账单，不接着下别的单。
  - 不符合（周期、每月价、总价）的款只通知一次，不下单。下单后写 `data/fac_autobuy_done.json`
    并自动暂停，在 TG `/autobuy` 里恢复才会再买。
- 两个页面之间至少隔 `page_spacing_seconds`（2026-11-28 起 1 秒，原来 4 秒），每次打开页面后
  另等 2 秒让 Livewire 加载完。
- 付款：购物车默认勾着“用余额付款”，程序不去动它。余额够就当场付清；不够就留下未付款账单，
  TG 发账单链接让你手动付。

账号在 `data/fac_account.env`（`FAC_EMAIL`/`FAC_PASSWORD`），登录状态在 Chromium 资料目录
`data/fac_profile/`，都是 0600/0700，不进 git。`paymenter_remember` cookie 有效 30 天（从登录那天算，访问不会延长），过期后
程序会自己重新登录。另外白天查登录时发现它 48 小时内到期（`relogin_before_hours`），就先主动重新登录一次：只删本程序的
session/remember cookie 再登录（不点退出，免得你自己设备上的登录也失效），成功后 TG 报新的到期时间；
失败就放回旧 cookie，6 小时后再试。第一次会在 2026-12-07 09:05（旧的 12-08 22:43 到期）。手动命令（要套 `xvfb-run`）：

```bash
xvfb-run -a .venv/bin/python -m watcher.fac_autobuy --check-login
# 测试下单：只在余额低于总价时才点结账（保证不扣款），然后自动取消新服务。
# 只用公开在售的正价商品测试，不要用隐藏链接。
xvfb-run -a .venv/bin/python -m watcher.fac_autobuy --test-url <商品链接> --cancel-after
```

服务：`cp deploy/fac-autobuy.service /etc/systemd/system/ && systemctl daemon-reload &&
systemctl enable --now fac-autobuy`。改了触发钩子后，`fac-tg-watch` 和 `vps-stock-watch`
都要重启才会写触发文件。

**BOIL（BOILCLOUD）抢购程序（2026-11-11 起）**

`watcher.boil_autobuy`（`deploy/boil-autobuy.service`）和 FAC 一样不自己轮询，靠 BOIL TG 转发和
`boilcloud_sale` 写到 `data/autobuy/boil_triggers/` 的触发文件唤醒，武装规则、公开规则（TG 发出
即公开；只被网站监控看到的 festive-offer 要等出现在商城侧栏菜单才算公开，期间每 2 分钟不登录看一次
公开页的菜单，绝不登录打开隐藏页；公开后满 4 秒才下单）、TG `/autobuy` 暂停/恢复都和 FAC 相同。

- 目标（用户 2026-11-11，2026-11-24 改成下面的规则，`boil_autobuy.targets`）：每类各买一台，两类都买到才自动停。
  两类都必须是**动态 IPv4**（用户 2026-11-24；BOIL 管理员说过没写“動態”的一律是静态）：要有一个说 IPv4
  或泛指 IP 的“動態”（“動態 IP”“動態 PPPoE IP”），且没有说 IPv4/泛指 IP 的“靜態”；只关于 IPv6 的
  動態/靜態不算数（`ipv4_dynamic()`：词后紧跟或紧前是 IPv6，或在“IPv6 /64（…）”括号里）。所以 SeedNet 普通款
  “HiNet IPv6 /64（SLAAC・動態） 動態 PPPoE IP”算动态，“靜態IPv4・動態IPv6”不算，“動態 IPv4・靜態 IPv6”算。
  只写 PPPoE、没写“動態”的不算（2026-12-20 用户确认，不加同义词）。
  另外不要 NAT/CGNAT、盲盒/福袋（日本 JCOM“動態 IP 位址「CGNAT」”不买）。
  - SeedNet（遠傳）（2026-12-20 改）：**活动机只有年付的款不限价**，不管型号、带宽
    （`sale_annual_any_price`），余额付得清就买，`max_total` 也不管它；余额不够就发 TG、不下单，活动后再充值。
    活动机（`is_sale`）= 在活动页（商品链接 `/store/festive-offer/…` 或从该分组页点进去），或带来链接的频道/官方帖子、
    商品自己的名称/说明里有活动词（`sale_event_words`：聖誕、跨年、元旦、新春、羊年等生肖年、活動、限定、限量、限購、抽獎、
    專輯……；不含“優惠”“補貨”，那是正价补货的常用词）。
    其他情况（多周期的款，活动机也一样；或者不是活动机的只有年付款）：折合每月 ≤ **同带宽正价的 75%**（`regular_month` +
    `regular_ratio`），用码、折扣后的价也算，挑折合每月最便宜的周期（年付更便宜就买年付）。正价表：BOIL 公开页 2026-12-20
    只有 SeedNet 300Mbps $38/月 → 上限 $28.5；表里没有的带宽按最近的一档线性推算（500M ≈ $63.3 → $47.5），读不出带宽按
    300M 算。带宽从名称（其次说明）里的 “300Mbps / 1 Gbps / 500M” 读。这种 SeedNet 也不受 `max_total` 限制，只看余额。
    同一个分组里有好几张 SeedNet 卡：先小带宽，再便宜的（折合每月），再年付。
  - 日本/美国（说明里有“日本”“美國”）（2026-12-20 改）：只看季付、半年付、年付（`cycles`，月付不看），折合每月 ≤ $40。
    日本必须写明动态；美国可以是静态（`static_ok`：卡上有“美國”、没有“日本”），但一样不要 NAT/CGNAT。
  - 顺序：A 号 SeedNet 绝对优先：同一个活动页里先试 SeedNet 的卡；日美只在余额能全额付清时才下单
    （`need_balance`），不会留下吃掉 SeedNet 预算的未付账单，余额不够就发一次 TG、保持武装，充值后自己再试。
    **B 号反过来**（`accounts.b.targets`）：先日美，没有、卖完或不符合再抢 SeedNet，两者互不留钱。
    年付活动和盲盒不会同时出（用户）；万一同时出，盲盒排最后，还要给年付目标留钱。
  - “只有年付”= 有年付、没有月/季/半年付（`short_cycles`）。每月价 = 今日总价（含设定费、用码后）÷
    周期月数；多个周期都符合时买折合每月最便宜的（一样便宜取长的）。今日总价另有硬上限 `max_total` $480
    （只管日美和盲盒，SeedNet 只看余额）。付款成功的 TG 里写付款后余额，提醒下次活动前充值。
  - 余额付款（2026-11-24 充值后 $600）。预计黑五、圣诞、新春前后出，按生肖起名（2026 马年 HiNet，2027 应为羊年）。
- 优惠码：BOIL 频道或官方账号（`staff_usernames`）发的帖子里“優惠碼/折扣碼/promo code：XXX”会被记下
  （`data/autobuy/boil_promo.json`，14 天），之后每次下单先在购物车页填码再看今日总价；普通群友发的码不用。
  没有商城链接的官方优惠码帖也会送到程序（relay 的 `promo_words`/`promo_url`），但只记码、不武装任何页面；
  新码会让之前因价格放弃的商品在下一次触发（festive-offer 开着时每 5 分钟一次）时再试。
- 哪些触发会武装：商品直链（`cart.php?a=add&pid=N`、`/store/<分组>/<商品>`）一律试一次，名称不符就放弃；
  分组链接只在帖子提到目标（SeedNet/日本/美国），或是 TG 发的 festive-offer 时武装；没有商城链接的目标活动帖
  武装 festive-offer；维护通知、HKT 补货这类帖子什么都不武装。`boilcloud_sale` 的触发带着每张商品卡的文字（`cards`），
  **要有一张卡完全符合还没买到的目标**（动态 IPv4、不是盲盒/NAT……，和下单同一套规则）才武装；只被网站监控武装的
  活动页，抢购程序看一次没有目标卡就解除武装，交回监控每 5 分钟看。2026-11-24 起（用户）网站监控只看 festive-offer，
  不再读台湾/日本/美国的普通分组：活动款一定放在活动页（`watch_groups` 代码保留）。普通分组里没有可试的商品了就解除武装。
- 轮询节奏（2026-11-27 起，用户）：武装后前 10 分钟每 20 秒查一次，之后每 5 分钟（和网站监控一样），整点冲刺另算。
  起因：黑五盲盒挂在 festive-offer 上，卡片文字写着 SeedNet/日本等奖品，旧规则只看关键词，监控每 5 分钟把抢购程序重新
  武装一次，它就每 60 秒刷活动页，从 11-26 23:00 刷到 11-27 16:44（加上监控一天约 1700 次），被 BOIL 的 Cloudflare 拉黑
  了 AWS 的 IP（403 “Attention Required”）。
- **两条线**（2026-11-27 起，用户）。起因是 BOIL 黑五第二弹的总结写着「已拦截脚本刷新与直链下单 370+ 次」：
  - 刷新线：网站监控、抢购程序看活动页、整点冲刺、菜单检查，一律不登录。
  - 购买线：只在下单时用登录状态。顺序是先打开活动页，再点那张卡自己的「立即購買」链接（请求带 Referer = 活动页），
    或者直接打开 TG 帖里的链接（和卡片按钮是同一个地址），然后配置、结账。**不再用 `cart.php?a=add&pid=N`**（这就是他们说的直链）。
- TG 链接显示「缺貨中」：帖子有时比放货早两秒（11-26 帖子 22:59:58，放货约 23:00:00）。这时如果它可能是目标，就每 1 秒再开一次，
  最多 60 秒（`rush_*`），有货马上下单，60 秒还没货就发 TG 并放弃。重试时购物车里本来就没东西，所以每次只请求那一个链接。
  判断「可能是目标」：帖子文字完全符合目标（名称词对、没有排除词）就算；否则看公开活动页上同一链接的那张卡
  （多一个不登录的请求）。盲盒帖写了「日本」，但卡片是盲盒，所以不重试。只被网站监控看到的商品链接缺货就直接放弃。
- 被拦（403/429/验证页）：发一次 TG（带上已公开的链接，方便手动去买），**60 分钟内不再访问 BOIL**（`blocked_pause_minutes`），
  期间新来的链接也等着；**不换 IP 继续冲**（现行做法，待用户最后确认；理由：被拦说明已被认成脚本，同一个账号马上换 IP 再来，
  更容易把账号和脚本连在一起；TCS 换 IP 要约 30 秒，盲盒 13–33 秒就卖完了，来不及；而且那台还是 FLVX 落地机，换 IP 会断用户连接）。
  登录检查遇到 403 也一样（以前会让进程崩溃重启）。
- 出口：抢购程序和 `boilcloud_sale` 都走 `proxy: socks5://127.0.0.1:1082` = `boil-egress.service`（ssh -D 到 TCS SeedNet
  `tcsseednet.imgamer.top`，动态 IP，被拉黑可以换 IP；那边的 key 限定只能转发到 `cloud.boil.network:443`，不能登录）。
  隧道断了（连不上代理、请求还没发出去）：这条出口算断 10 分钟（`tunnel_down_minutes`），有备用出口的号改走下一条；
  **没有就报错停在那，绝不从本机直连**（每个号只走自己的 IP，用户 12-20；2026-12-26 04:34 旧的「直连 10 分钟」让 B 号从
  newbox104 洛杉矶 IP 登录了 BOIL，当天删掉）。发一次 TG「出口不通，这个号抢不了」（同一条出口 30 分钟内不重复）。
  结账 POST 如果中途断开，不重发（可能已经到了 BOIL，交给结账自己的账单检查）。监控（2026-12-07 起）改走探寻组，见上面 `boilcloud_sale` 一节。
- 纯 HTTP（requests），不开浏览器：WHMCS 登录页没有验证码（`recaptchaSiteKey` 为空）。登录状态
  存在 `data/boil_cookies.json`，账号在 `data/boil_account.env`（`BOIL_EMAIL`/`BOIL_PASSWORD`），都是 0600、
  不进 git；空闲时每 12 小时检查一次登录。
- 下单（2026-11-27 起照页面自己的步骤走，每步带上一页作 Referer，POST 带 Origin）：卡片的「立即購買」或 TG 帖里的链接 →
  配置页（按上面的规则选 `billingcycle`，下拉选项取默认/第一个不加价的，不勾附加项，主机名 `boilvps`，随机 root 密码；
  像页面一样 ajax 提交）→ 购物车页 `cart.php?a=view`（有码就在这页 POST `promocode`）→ `cart.php?a=checkout` 读
  `#totalDueToday` 和“可用信用餘額” → 勾服务条款提交（页面默认就选“从信用余额扣款”，程序不改）。下单这几步之间隔
  1 秒（约定的抢购目标；2026-11-26 前是 1.5 秒），平时轮询和菜单检查隔 4 秒。
- 清空购物车：打开购物车页，有东西才提交页面上「清空購物車」的表单（POST）。2026-11-27 直接 GET `cart.php?a=empty`
  被 BOIL 回了 403（同一时间活动页正常），所以浏览器不会自己打开的网址一律不用。已知是空的就不看。
- **Cloudflare 验证（2026-11-27 起）**：BOIL 给 `cart.php`（购物车、配置、结账）加了 Cloudflare 的浏览器验证（403「Just a moment...」，
  响应头 `cf-mitigated: challenge`；不登录也一样，不是账号问题）。纯 HTTP 过不去，但真 Chromium 会自己通过（约 15–25 秒）。
  通过后拿到的 `cf_clearance`，配上同一个浏览器标识（UA）、同一个出口 IP，纯 HTTP 也能进。所以：
  - 下单仍是纯 HTTP（快，省内存）。请求遇到验证页时，开一次普通 Chromium（照 FAC 的做法：先单独启动，Playwright 再连上去，
    不用 Playwright 直接启动），资料目录 `data/boil_profile`，CDP 端口 9294。它只让 BOIL 和 `challenges.cloudflare.com`
    走隧道（PAC），打开购物车页，等验证通过，把 `cf_clearance` 和 UA 交给两条线，存到 `data/boil_clearance.json`，然后关掉。
  - **2026-11-28 起（用户）**：续通行证改在后台线程里做（`keep_clearances`，同一时间只开一个 Chromium），下单不用等浏览器。
    「被要求验证」不再按被拦处理（真被拦，也就是 403 但没有 `cf-mitigated: challenge`，照旧停 60 分钟、不换 IP）：
    - 没在盯链接时：记下主出口要续，后台按 2 → 5 → 10 → 30 分钟的间隔重试（`clearance_backoff_minutes`），连续 3 次失败发一条 TG。
    - 抢购途中（有武装的链接）：被挡的这一步（GET 或 POST，包括最后的结账提交）换到下一个通行证还新的备用出口重发。
      验证页是 Cloudflare 回的，BOIL 根本没收到，所以重发不会下两单。备用都不行，就回主出口等：后台每 3 秒重新验证一次，
      不停，最多等 10 分钟（`challenge_wait_minutes`），同时 TG 发链接让你可以手动买。超时就这一轮放弃，链接保持武装。
    - 每次验证的等待上限（2026-11-29 起，用户）：有武装的链接时 11 秒（`urgent_clearance_timeout_seconds`），没过就关掉、3 秒后重开；
      平时 60 秒（`clearance_timeout_seconds`）。实测 49 次通过都在 5–10 秒（有一次 17 秒），卡住的等满 60 秒也没过。
    - 抢购组（`backup_exits`，用户 2026-11-28）：主出口 TCS SeedNet → DataWave HK2 → BestVM HK 年付。备用只给登录线下单用，
      刷新永远只走主出口；只在警戒窗口或盯链接时提前续好各自的通行证（`data/boil_clearance_<名字>.json`）。
      BOIL 的登录不绑 IP（11-27 从 AWS 换到 TCS 没掉线），所以同一份登录可以换出口。每次下单先走主出口，主出口的通行证不新了才从备用开始。
      `--check-exits` 不登录逐个检查出口；`--dry-run-url … --exit 名字` 从指定出口跑 dry run。
  - 保鲜：**2026-12-10 起（用户）不再定时打开购物车页**（以前空闲时每 30 分钟登录着看一次，是主账号白天唯一的足迹），
    抢购时也不看。购物车只在「可能有东西」时（程序刚启动、上一次下单加过东西）于下单前清一次。通行证只靠后台按年龄续。
  - **有预兆马上换新通行证（2026-12-10 起，用户）**：警戒窗口一打开、或有链接被武装，每个出口立刻续一张新的
    （刚续过的也再续一次：BOIL 若在开活动页前调了 Cloudflare，新的一张是在新设置下拿的），30 分钟足够撑过一场约 10 分钟的活动。
    续的时候 HTTP 照用旧的，新的到手才换。平时的后台续约照旧，给没有预兆、直接发链接的活动用。
  - 隧道的 key 也放行了 `challenges.cloudflare.com:443`（验证要用）。服务改成在 `xvfb-run` 下运行，MemoryMax 700M
    （Chromium 开着时约 470 MB 峰值）。
- **TG 警戒窗口（2026-11-27 起，用户）**：TG 本来就是推送的，但第一弹的推送晚了约 5 秒（第二弹 2.6 秒；中继日志常见
  `PersistentTimestampOutdatedError`，即 Telegram 拉频道更新时内部出错）。所以有信号时，中继额外主动拉频道最新一条：
  - 谁开窗口（都写 `data/autobuy/boil_alert.json`，`fac_trigger.open_alert`）：监控看到活动页开放或清空/关闭 → 30 分钟，
    每 5 秒，每个整点 :59:00–:01:30 每 2 秒；抢购程序看到符合目标、还没货的卡 → 同上；频道或官方账号发预告帖（`prep_words`，
    没有商城链接）→ 20 分钟每 3 秒，帖子里写了时间（「23:00」「0:00 JST」）就改成那个时间前 2 分钟到后 3 分钟、每 2 秒。
  - 限制：同一种信号一小时内只开一次；每天最多拉 600 次（`pull_daily_cap`）；遇到 FloodWait 就停拉 30 分钟以上，只靠推送。
    平时完全不拉。拉到的帖子和推送来的走同一套处理（按内容去重，不会处理两次）。
  - 窗口期间抢购程序每 0.2 秒看一次触发文件（平时 1 秒）。
- **TG 发活动页链接（2026-11-28 起，用户）**：频道或官方账号发的是活动页链接、页面上符合目标的卡还没货，
  也和商品链接一样每 1 秒看一次（不登录），最多 60 秒，之后照常（前 10 分钟每 20 秒、再之后每 5 分钟），不解除武装。
  已经在盯的链接又被新帖子提到时马上看一次，不等下一轮。
- 整点冲刺（用户 2026-11-26；**2026-11-28 起关闭**，`bursts: false`：BOIL 的 TG 帖子和库存同时到甚至更早，以 TG 为准）：BOIL 整点放货（黑五盲盒：0 库存的卡先挂在公开的 festive-offer，
  0:00 JST 放货，1 分钟卖完）。公开的活动分组里出现**符合目标**但还没货的卡时，发一次 TG，然后在台湾时间
  8–23 点每个整点前 30 秒到后 60 秒，每 3 秒看一次这个分组，有货马上下单；冲刺开始时先确认登录、清空购物车、
  预读最新账单号（结账前不用再读）。从第一次看到这张卡起最多盯 36 小时。不符合目标的卡（比如盲盒）不会触发。
  每次冲刺约 32 个请求，一天最多 16 次（约 510 个）。配置在 `DEFAULTS` 的 `burst_*`。结账表单如果不是已登录账号（`custtype` 不是
  `existing`）就不提交，先重新登录。
- 结账 20 秒没回应就发 TG 让你手动接手；之后查账单列表有没有新账单，绝不重复下单。
- **付款成功才算（2026-11-27 起，用户）**：BOIL 付款时才扣库存，没付款的订单什么都不占；付了款也不一定抢到
  （库存不够时 BOIL 会退款或取消），抢到的人会收到 BOIL 的确认邮件。所以：
  - 下单前：今日总价要余额付得起，否则不下单（TG 提醒充值，保持武装）。A 号日美在 SeedNet 还没买到、同一活动也卖 SeedNet 时，
    付完还要留 SeedNet 的年付线（$28.5×12 = $342）：余额 $600 时日美今日总价最多 $258；要抢 $40/月的日本年付，余额要 ≥ 约 $822。
  - 结账后没付清：马上用账单页的“使用余额”付，最多 3 次；还不行就发紧急 TG（不算买到），之后 2 分钟（`pay_retry_seconds`）
    每 10 秒再试，期间不下第二单；2 分钟后放弃这张账单，继续抢。
  - 付款成功：记成 `state: paid`，这一类暂停（两类都付了就整个暂停），TG 说明要等确认邮件。然后在 3、10、30、60、180 分钟
    查账单和「我的产品与服务」（`service_rows`：`status-active` 可用 / `pending` / `terminated` 已刪除 / `cancelled`）：
    开通了（active）→ TG「开通了」；账单退款/取消或服务被取消/删除 → 撤销（标记改名 `-lost-时间`），自动恢复继续抢；
    180 分钟还是待处理 → TG 提醒看邮件，没抢到就在 TG /autobuy 恢复。这些检查在暂停时、重启后也照做。
  - 活动页出现目标卡（还没货）时顺便读一次余额，不够 SeedNet 年付上限就在那条 TG 里提醒充值。
- 通行证有效期：实测 30 分钟（6 分钟的能用，30、36 分钟的被要求重新验证），所以提前续：平时每次在 20–26 分钟之间
  随机挑一个时间续（2026-12-10 起，用户；以前固定 27 分钟，在 BOIL 的 Cloudflare 记录里像钟表一样准），
  有警戒窗口或正盯着链接时 20 分钟就续（`clearance_renew_*`），一天约 60 次 Chromium，每次约 25 秒。
- 下单每一步的间隔（2026-12-10 起，用户）：从**上一页传回来**开始算，每步随机 1–2 秒（`order_spacing_seconds: [1, 2]`），
  选配置那页（周期、主机名、密码、系统）提交前随机 2–3 秒（`configure_spacing_seconds`），像人看完页面再点；以前是从上一个请求发出去开始算、固定 1 秒。最后的结账提交前也等一次，结账页和提交之间读账单列表
  （用来认出新账单）也按 1–2 秒，不再是 4 秒。其他间隔（刷新 4 秒、TG 链接缺货时每 1 秒）也改成从页面传回来开始算。
- **主账号的出口（2026-12-11 起，用户）**：平时走 HK99U（BOIL 的 Hyper HKT，动态 IP，`boil-exit-hk99u.service` → :1089），
  备用是 158（BOIL 的蛇年 HiNet，动态 IP，`boil-exit-158.service` → :1090）。两条隧道用 newbox104 上的
  `id_ed25519_boil_main`（用户要求不加限制），两台的 fail2ban 白名单都加了 newbox104。158 平时完全不碰，有预兆时才拿通行证。
  - **所有买家出口只走 IPv4（2026-12-11 起，用户）**：HK99U、158、PQS 的 `/etc/gai.conf` 都加了
    `precedence ::ffff:0:0/96 100`（备份 `.bak-20261211-ipv4`），之前 BOIL 看到的都是它们的 IPv6。探测组不改（活动页没有验证）。
    原因和检查方法见 `docs/autobuy-lessons.md` §4a 第 5 条。
  - 有预兆时：HK99U 的通行证还剩 ≥ 15 分钟（`presale_check_remaining_minutes`）就**不删**，带着它打开一次购物车页：
    Cloudflare 还认就照用（到期时间不变），要求验证就过一次换新的；剩不到 15 分钟才删掉重拿。158 每次都重拿。
  - HK99U 被 BOIL 拦（HTTP 403/429/拦截页，或浏览器续约时打开的是拦截页）或隧道断了：主账号（连刷新）马上改走 158，
    被拦的请求从 158 重发；HK99U 停用 `blocked_pause_minutes`（60）分钟，之后没在抢购、没有警戒时自动换回。
    两个都被拦才像以前一样整体停 60 分钟。主账号不再直接从 newbox104（洛杉矶）直连。
  - TCS SeedNet（`boil-egress` :1082）留给以后的其他账号；马年（:1081，DMIT 监控也在用）留给抽奖号。
  - 隧道监视（2026-12-11 起，用户）：每 60 秒看一次每个出口本机的 SOCKS 端口（只连本机，不发任何请求出去），
    断了 ≥ 10 分钟（`tunnel_alert_minutes`）发 TG，恢复了再发一条；夜间暂停时只记日志，到 09:05 还断着就报。
    起因：12-11 158 从 04:02 断到 13:35（厂商那边断线），没有任何通知。`--check-exits` 遇到不通的出口也只记这一条，接着查下一条。
- **第二个主账号 B 号（2026-12-11 起，用户）**：和 A 号（happyli1）规则一样、完全分开（登录、充值方式、出口都不同），
  `boil-autobuy-b.service` = `--account b`，配置是 `boil_autobuy.accounts.b` 叠在主配置上（自己的登录文件
  `data/boil_b_account.env`（不进 git）、cookie、标记、优惠码、触发队列、浏览器 profile / 端口 9296、通行证文件）。
  TG 每条消息前面标 `[A号]` / `[B号]`，/autobuy 菜单里是两个抢购程序（boil、boil_b）。
  - 出口（2027-01-02 起，用户）：Fachost SeedNet 那台机器（`mmwx-facseed`，facseednet.imgamer.top，mmwx 节点 14）的
    SeedNet 家宽动态 IPv4（01-02 是 112.105.122.221），`boil-exit-facseed.service` → :1104（`exit_name: facseed`）；备用（01-02，用户）
    是同一台的 IPv6 `facseed-v6`（:1193，`boil-exit-v6` 骑在 :1104 上，01-02 是 2001:b011:b000:abb4:be24:11ff:fe6b:1823），IPv4 不行才用。B 号 12-12 就是用这台的 IP 注册的，A 号从没用过。那台机器上的钥匙只放行 `cloud.boil.network:443` 和
    `challenges.cloudflare.com:443`（外加这两个域名的 5 个 IPv6 地址，和 PQS、马年一样写死），`/etc/gai.conf` 优先 IPv4（和 PQS、马年一样），fail2ban 放行 newbox104（备份 `*.bak-20270102-boil-b`）。
    朋友订阅那段下线了：订阅里测过的节点全都过不了 Cloudflare（下面这些，再加 tw61 自己 01-02 10:47 测试转圈 61 秒、cart 403，
    12-26 起就过不了），`boil-exit-tw61.service` 和 `tw-sub-refresh.timer` 已停用（`tw_sub_refresh.enabled: false`，设置留着备用）。
    以下是 12-15～01-02 的旧记录。
  - 旧出口（2026-12-15～2027-01-02）：只走朋友订阅里的 61.61.100.10（AS9919 桃园），TW-4789 → :1092，
    备用（2027-01-01 晚起，用户）：同一份订阅的两个节点，只给 B 用，浏览器都用 Camoufox（`backup_exits` 里 `browser: camoufox`，
    主出口 tw61 还是普通 Chromium）：TW-26021 → :1093（tw26021，60.249.1.53，HiNet AS3462 台中；12-07 和 01-01 两次全量扫描
    名字和 IP 都没变）、TW-22524 → :1103（tw22524，124.218.128.141，AS9922 新高雄寬頻；12-11 起每一份订阅里都在）。
    B 的三个出口分属三家网络。两个备用都「跟节点走」（`tw_sub_refresh` 里 `follow: node`）：IP 变了照常用，发 TG 并自动安排一次
    不登录的 BOIL 测试（见下面「B 号出口自动跟订阅」）。
    之前的备用都是 TANet，都不行：12-31 TW-8525（140.127.157.164）两次过不了 BOIL 的 Cloudflare（17:16 Chromium 转圈 61 秒；
    20:43 Camoufox 点了 5 次框、60 秒）；TW-8554（140.127.170.242）01-01 10:37 测试时连 BOIL 都没连上；TW-9617（140.127.157.159，
    和 TW-8525 同一个 /24）01-01 16:23 Camoufox 点了 5 次框、61 秒没过。01-01 17:12 在 newbox104 上重扫了整份订阅
    （`/root/tw-campus-sub/scan.py`，每个节点只测 1.1.1.1，两遍）：163 个节点 = 163 个 IP，大多是 HiNet，
    140.127.157.x 还有 12 个（不再考虑），再从里面挑了这两个。
    （12-15～12-30 没有备用：同 IP 的 TW-4876 那时已从订阅里消失）。`boil-exit-tw61.service`（xray，配置 `/etc/boil-exit-tw61/config.json`，
    0600，含订阅 UUID，不进 git）。订阅流量有限（12-15 约剩 1.6 GB / 3 GB），B 平时休眠，只在抢购时用。
    12-11～12-14 B 平时走 PQS TW（`boil-exit-pqstw.service` → :1091）；PQS 现在只给抽奖号 C 用。
    PQS 是线上 FLVX 落地机，所以 key（`id_ed25519_boil_b`）限制成只能连 `cloud.boil.network:443` 和
    `challenges.cloudflare.com:443`（浏览器过验证要用第二个）。
  - 触发扇出：TG 中继和 boilcloud_sale 的 `autobuy_trigger_dir` 是列表，每个触发给每个账号的队列各放一份（抢购程序读完就删）。
  - **休眠（2026-12-12 起，用户；以后加的账号也一样）**：`dormant: true`。平时对 BOIL 一个请求都不发：不续通行证、
    不查登录，启动时和 09:05 夜间暂停结束时也不续不查（启动只发一条「已启动（休眠）」TG，09:05 不发）。原来只有 A 号的 HK99U
    每 20–26 分钟续一次（这么多账号都定时续不像人）；2026-12-19 起 A 号也休眠，平时没有任何账号访问 BOIL。有预兆（警戒窗口）或开抢链接（TG / 活动页，扇出给每个账号）就唤醒：
    先给每个出口续通行证、登录（失败 30 秒后再试），然后照常抢。代价：唤醒时现过一次验证（约 10–15 秒）；
    没预兆直接开抢的情况用户接受（探测组和 BOIL 的群都盯着）。
- **盲盒（2026-12-11 起，用户，每个账号都买；C 号只买它）**：第三个目标 `luckybox`（盲盒 / lucky box / 福袋），每个账号一份（每人限購一份）。
  不看动态 IP、NAT，没有价格上限（不一定还是 $111），任意周期挑今日总价最便宜的；余额要全额付清；`max_total` 480 照样管。
  活动页上出现盲盒卡也会唤醒抢购程序。
  - 给 SeedNet 留钱（用户，2026-12-11：一次活动只发一个公告，要么只有抽奖、要么只有年付、要么两个一起）：
    只有**同一场活动里也卖 SeedNet**（而且还没买到）时，盲盒和日美才要付完后还剩 $342；只有盲盒的活动就直接买盲盒。
    同一场的卡来自刚读的活动页；TG 直接发商品链接时，只在余额不够「总价 + $342」时才多读一次公开活动页判断。
- **B 号用浏览器下单（2026-12-11 起，用户，和 FAC 一样；A 号仍是 HTTP）**：`order_mode: browser`，整单在 Chromium 里点：
  活动页的「立即購買」→ 配置页填好点「繼續」→ 购物车「結帳」→ 勾余额和服务条款点「完成訂購」，账单检查仍是 HTTP。
  下单浏览器单独的 profile（`data/boil_b_profile_buy`）和端口 9297，有预兆时就先开好（冷启动约 1 秒），没预兆了就关；
  验证页浏览器自己过，拦截页 → 换出口。B 号进程 MemoryMax 2000M（两个 Chromium 可能同时开）。
  - 实测 2026-12-11（B 号走 PQS，公开正价 iCable，dry run 到结账页为止，各 3 次）：从活动页到结账页 HTTP 10.0–11.0 秒、
    浏览器 10.0–11.5 秒，平均都约 10.5 秒（其中约 7 秒是故意的 1–3 秒间隔）。浏览器每页多约 0.5 秒渲染，但配置页
    「繼續」后自己跳到购物车，比 HTTP 少一步。没有预兆的 TG 链接要再加约 1 秒开浏览器。最后「完成訂購」那一步没法测（会真下单）。
  - 一次性测试：`--order-mode http|browser` 换方式，`--referer 活动页` 先开活动页再点卡（和正式一样），结束打印整段耗时。
- **抽奖号 C 号（2026-12-15 起，用户）**：同事自己的账号（他自己充值，每人限購一份不冲突），余额 $115，**只买盲盒**
  （`targets` 只有 `luckybox`，不给 SeedNet 留钱）。`boil-autobuy-c.service` = `--account c`，登录在 `data/boil_c_account.env`（不进 git），
  出口只走 PQS TW（:1091，这台只给 C 用），没有备用；和 B 一样休眠，有预兆才醒。TG 前缀 `[C号]`。
  - **全部用 Camoufox**（`order_mode: camoufox`，`watcher/fox.py`；用户：以后加的账号也都用它，A/B 不变）：续通行证和下单
    都是 Camoufox（Firefox），步骤和 B 号的浏览器下单一样；验证页卡住 4 秒后会点 Turnstile 框（最多 3 次）。每个账号一个**固定身份**：
    第一次启动时抽一次指纹（Windows、zh-TW、台北时区）存到 `data/boil_c_profile.fox.json`（0600），以后两个浏览器都用它，
    UA 不变（cf_clearance 绑 UA）。Camoufox 用单独的 venv `.venv-fox`（camoufox 0.5.9 要 Playwright 1.62，`.venv` 留在 1.60 给 Chromium），
    浏览器本体在 `/root/hen-stealth/home/.cache/camoufox`（unit 里设 `XDG_CACHE_HOME`）。Xvfb 屏幕 1920x1080。
  - 2026-12-15 10:25 一次性登录测试（PQS，出口 36.232.15.214）：没出验证页，登录页 1.9 秒，登录 2.3 秒，每页约 2 秒；
    浏览器峰值 706 MB（8 个进程），CPU 13.6 秒，启动 1.7 秒。
  - 步骤间隔（用户 2026-12-15：Camoufox 点之前鼠标会像人一样移过去，本身就有停顿）：C 号 `order_spacing_seconds` 0.3–0.8 秒、
    配置页 1–2 秒（B 号 1–2 / 2–3 秒），鼠标移动最长 0.7 秒（`fox_humanize_seconds`，Camoufox 默认 1.5）。
    实测（公开正价 iCable，dry run 到结账页）：活动页 → 结账页 B 间隔时 13.3 秒，缩短后 11.0–13.0 秒（PQS 网络波动 ±1 秒），
    B 号 Chromium 约 10.5 秒。通行证过期时每页先过一次验证（Camoufox 1 秒内自动过，偶尔要点一下框）。
  - 浏览器认验证页（两种浏览器都用）：标题 Just a moment / 請稍候 / 请稍候、URL 带 `__cf_chl_`、或页面有 `_cf_chl_opt`；
    刚过验证时再等页面 load 完才读（12-15 Camoufox 读太早 → 「没有商品配置表单」，购物车还留了测试商品，已修）。
- **抽奖号 D 号（2026-12-15 起，用户）**：另一位同事自己的账号（他自己充值），和 C 号一样只买盲盒、Camoufox（自己的固定身份
  `data/boil_d_profile.fox.json`）、休眠，`wake_slot` 3。出口是 TCS SeedNet 那台（`boil-egress` → :1082，BOIL 看到 IPv4，
  12-15 是 123.204.5.219），只给 D 用，没有备用。`boil-autobuy-d.service` = `--account d`，登录在 `data/boil_d_account.env`（不进 git）。
- **抽奖号 E 号（2026-12-24 起，用户）**：第三位同事自己的账号，2026-12-20 经 NexKR 用 Camoufox 注册（身份 `data/boil_e_profile.fox.json`
  就是注册时抽的那份），12-24 他用 USDT（Polygon）充到 $111。和 C/D 一样只买盲盒、Camoufox、休眠，`wake_slot` 4（D 之后再晚 5–15 秒），
  TG 前缀 `[E号]`。出口只走 NexKR（KT 韩国，固定 IPv4 218.50.130.172，没有 IPv6）：`boil-exit-nexkr.service` → :1102，
  只给 E 用，没有备用（用户：E 只能从这个 IP 登录）。NexKR 是线上 FLVX 落地机，所以 key（newbox104 的 `id_ed25519_boil_e`）跟 PQS 一样
  限制成只能连 `cloud.boil.network:443` 和 `challenges.cloudflare.com:443`；NexKR 的 fail2ban 白名单加了 newbox104
  （备份 `*.bak-20261224-boil-e`）。`boil-autobuy-e.service` = `--account e`，登录在 `data/boil_e_account.env`（不进 git）。
- **触发要发给每个账号（用户 2026-12-15 提醒）**：加账号时要把它的 `trigger_dir` 同时加进 TG 中继（`fac_tg_watch` 的 BOIL relay）
  和 `boilcloud_sale` 的 `autobuy_trigger_dir` 列表，然后重启 fac-tg-watch 和 vps-stock-watch；
  测试 `test_every_account_gets_every_trigger_in_the_real_config` 会检查真实 config.yaml，漏了就失败。
- **错开唤醒（2026-12-15 起，用户）**：只有提醒窗口（还没有开抢链接）时，休眠账号按 `wake_slot` 依次醒：B 在窗口开后 5–15 秒，
  C 再晚 5–15 秒（第 N 位等 N 段随机 5–15 秒，`wake_gap_seconds`；2026-12-18 起，原来 10–20 秒），后面的账号依次往后排。
  同一个窗口里所有账号用同一串随机间隔（种子 = 窗口开始时间），所以相邻两个号一定隔 5–15 秒、顺序固定（以前各抽各的，
  6 个号时约 45% 的机会有两个号 3 秒内一起醒）。预警到开卖一般只有 3–5 分钟：6 个号、三台探寻时最坏约 3.7 分钟全部就绪
  （发现 100 秒 + 最后一个醒 75 秒 + CF 约 45 秒），所以每个只错开几秒到十几秒。已经有开抢链接（TG 链接、活动页目标卡）时不等，全部马上醒。
  A 号 `wake_slot` 0：窗口一开就醒。
- **登录跟 IP 绑定，每个出口各登录一份（2026-12-19 实测，用户）**：在 HK99U 登录后，同一份 cookie 走 158 是「未登录」，
  回到 HK99U 仍登录；在 158 再登录一次后两边同时有效（30 秒后再查也都在）。购物车也在这份登录里。所以：每个出口有自己的
  cookie（主出口 `cookie_file`，备用 `<cookie_file 名>_<出口名>.json`）；下单途中换出口时不在新出口重发这一步，而是马上从活动页
  重新开始（新出口有自己的登录和购物车；被挡的那一步 BOIL 没收到，不会重单）。A 号每天 09:05 要重新登录也是这个原因（HK99U 凌晨换 IP）。
- **A 号改 Camoufox + 休眠（2026-12-19 起，用户）**：和 C/D 一样 Camoufox（固定身份 `data/boil_fox_profile.fox.json`，
  `.venv-fox`），平时不续不查，测完一次就休眠（开抢时 BOIL 会调高 CF 等级，反正要重新验证）。B 号保持 Chromium + 鼠标点框。
  HTTP 下单和旧浏览器带鼠标的测试以后可能放到抽奖号上（未定）。
- **保持就绪的出口（`ready_exits`，2026-12-19 起，用户）**：预兆/开抢链接一来，每个出口先过一次 CF，再用自己的会话登录
  （预警时按正常间隔，没急；已有开抢链接时登录页间隔 1–2 秒）。A 号只保持 3 条：HK99U、158、马年；其中哪条隧道断了、被拦或过不了
  CF，就按顺序让下一条（IPv6）顶上，同时只保持 3 份登录。B/D 只有一个出口；C 是 PQS + PQS IPv6 两条。
- **备用浏览器（2026-12-19 起，用户）**：浏览器下单、有两条以上就绪出口的账号（A、C），在下单浏览器旁边再开一个浏览器，
  停在下一条就绪出口上、已登录（开一次账户页）。下单浏览器碰到 CF 验证（完成訂購之前）时不等：
  1. 备用浏览器能用 → 订单马上改到它那边从头下，被挡的那个留着自己过验证（在下单步骤的间隔里顺手点框；过了就变成新的备用）；
  2. 备用那个也在过验证 → 关掉被挡的下单浏览器，在下一条能用的出口开新浏览器（约 2 秒，带好那条的通行证和登录）；
  3. 都不行 → 就在原地等验证，哪个浏览器先过就用哪个。
  每个账号同时最多 2 个浏览器（另有续通行证的浏览器偶尔短暂开一下）；两个浏览器共用一个 Playwright（同一线程只能有一个）。
  完成訂購之后碰到验证绝不换浏览器（防重单）。2026-12-19 A 号实测：3 条就绪（马年断着，HK99U IPv6 顶上）37 秒，
  过 CF 5–14 秒/条；HK99U 的下单浏览器当场被要求验证，同一毫秒交给 158 的备用浏览器；整个进程内存峰值约 1.4–1.6 GB。
- **抢 BOIL 时 DMIT 暂停探寻（2026-12-19 起，用户）**：BOIL 的提醒窗口、任何 BOIL 账号有开抢链接或正在下单时，
  `dmit-autobuy` 不跑探寻（`pause_for_boil`，读法同语音守护），把浏览器内存让给 BOIL；DMIT 的 TG/监控提醒照常处理。
- 两种模式都在打开活动页**之前**清空旧购物车（以前是开了活动页、清完购物车再点卡）。
- HTTP（A 号）配置页「繼續」之后**马上**打开购物车，不再等 1–2 秒（用户，2026-12-11）：浏览器里这是页面脚本自己跳过去的，
  不是人点的，等一下反而不像浏览器。实测配置提交 → 购物车 0.76 秒（以前 2–2.5 秒）。
- **账单号提前读（2026-12-11 起，用户）**：下单后要认出哪张是新账单，所以要先记下账户当前最新的账单号（从 BOIL 的账单列表读，
  不是从 TG）。以前在结账页和「完成訂購」之间读，白占约 2 秒；现在只要「可能要开卖」（警戒窗口、TG 链接、活动页目标卡）
  就在后台用一份登录会话的副本先读好（`preread_invoice`，存 10 分钟，最多每分钟试一次），没预兆的 TG 链接也和打开活动页同时进行。
  下完一单就记住新账单号，同一场的第二单（SeedNet 后的盲盒）也不用再读。没读到就照旧在结账前读。实测 B 号读一次 1.2 秒。
- **置顶旧帖（2026-12-10 起，用户）**：BOIL 频道置顶一条旧帖（或群里由 BOIL 自己的账号置顶、或置顶的是他们自己的帖子/频道转发），
  中继会再发一次（标 📌），帖子里有 `prep_words` 就开警戒窗口（就算帖子带商城链接也开；置顶本身不唤醒抢购程序）。
  刚发出 10 分钟内就被置顶的新帖不重复处理（发帖时已经处理过）。
- **Cloudflare 变严（2026-12-17 起，用户：商家放货时一般会调高等级）**：
  - **点勾选框**：验证停在「Verify you are human」时，每个浏览器都会去点：Camoufox 本来就会；普通 Chromium（A 续通行证、B 下单）
    现在也点，先像 FAC 那样把鼠标分十几步移过去再点（`fox.click_turnstile(move=True)`）。从**页面打开**算起，Chromium 6 秒、
    Camoufox 4 秒还没自己过才点，没有验证页时什么都不做；要点的时候多约 0.3–0.5 秒。（第一版从浏览器启动就开始算，等于
    验证还在自己转时就点了，两次续通行证 14、20 秒，平时中位 9 秒，所以改了。）12-20 10:00 一次性的
    `boil-click-report-20261220` 会把改前改后的续通行证时间发到 TG。
  - **刷新一次**：续通行证时验证 `clearance_reload_seconds`（20 秒）还没过，就在同一个浏览器里刷新一次再等（抢购中那种 11 秒的
    急续不刷新，它本来就会关掉重开新浏览器）。下单浏览器只刷新**自己打开**的页面（`_bgoto`），验证 `browser_reload_seconds`（12 秒）
    还没过就刷新一次；**表单提交后的页面（配置页「繼續」、结账、完成訂購）绝不刷新**，免得把订单再提交一次。还不过就照旧放弃这次、换出口。
  - **卡住的页面存下来**：刷新前和放弃时存 HTML + 截图到 `data/debug/boil/`（四个账号共用，留最新 60 个文件），下次能看清是在等人点、
    在转圈，还是被拦了。
  - **IPv4/IPv6 混用**：浏览器过验证后，在同一页面读一次 `/cdn-cgi/trace`，记下 Cloudflare 看到的 IP（日志「Cloudflare sees the browser as」）。
    不是 `exit_family`（IPv4）就发一次 TG。普通 HTTP 带着 5 分钟内刚拿到的通行证还被要求验证时，在后台用 HTTP 也读一次 trace 跟浏览器的比：
    IPv4/IPv6 不一样（通行证对不上，会一直要验证）或动态 IP 刚换了，都发 TG；一样就只记日志。不占下单的时间。
- **IPv6 当最后的备用（2026-12-17 起，用户）**：下单先走 IPv4，按顺序 HK99U → 158 → 马年，都不行才用
  同几台的 IPv6：`hk99u-v6`（:1189）、`158-v6`（:1190）、`manian-v6`（:1192）。马年 12-17 接上：`boil-exit-manian.service`（:1101，A 号那把钥匙，但在马年上限制成只能连 BOIL 和验证域名，IPv6 地址也写死，跟 PQS 一样；那台同时跑 DMIT 的 `dmit-egress` :1081），马年上 gai.conf 也改成优先 IPv4（DMIT 那条隧道重连后也会走 IPv4）。当天未登录实测：IPv4 114.41.234.172 浏览器 11 秒过、IPv6 9 秒过，购物车 200。注意：BOIL 机器上的 FLVX 落地节点内置规则会挡用户代理访问 `boil.network`，SSH 隧道不经过它，不受影响。`boil-exit-v6.service` 是一个 xray（`deploy/boil-exit-v6.json`），
  在本机把 BOIL 和验证域名解析成 IPv6 地址（`targetStrategy: ForceIPv6`），交给同一条 SSH 隧道，出口机就用它的 IPv6 连过去。
  `backup_exits` 里写 `family: ipv6`（IP 检查按这个，不报「走了 IPv6」）和 `via`（骑在哪条隧道上：那条断了它也算断）。
  实测 12-17：HK99U IPv6 普通 Chromium 8.7 秒过验证。PQS、TCS 的钥匙只放行 `cloud.boil.network` 这个名字，直接给 IPv6 地址会被拒，
  12-17 起 PQS 那把钥匙另外放行这两个域名当时的 IPv6 地址（authorized_keys 里写死，Cloudflare 换地址就只是这条 IPv6 备用不通），C 号多了 `pqstw-v6`（:1191），B 号 01-02 起多了 `facseed-v6`（:1193，同样写死）；TCS 没有 IPv6（用户），D 号不加；tw61（B）那个节点没有 IPv6。
- **B 号出口自动跟订阅（2026-12-17～2027-01-02，用户；已停用，B 改走 facseed）**：12-17 发现 tw61 一连就断：订阅里 TW-4789 的入口地址变了
  （45.78.30.28 → 156.224.29.157），节点本身没变。`tw-sub-refresh.timer` 每 6 小时（03:20、09:20、15:20、21:20；用户 12-17：3 小时太勤了）跑 `watcher/tw_sub_refresh.py`：拉订阅
  （链接在 `data/tw_sub/sub.url`，不进 git），节点的入口地址 / UUID / path 变了就改 `/etc/boil-exit-tw61/config.json`（先备份）、
  重启、测试；测试走 1.1.1.1，不碰 BOIL（B 号休眠）。节点没了或出口不是 61.61.100.10，就一个一个试订阅里的其他节点（隔 3 秒），
  找到出口是 61.61.100.10 的就换过去。备用同一次拉取里处理；只有备用出问题时 TG 写明“主出口正常，B 号照常能抢”。
  **2027-01-01 起两个备用跟节点走（`follow: node`，用户）**：已经测过没问题的 IP 只要没变就不再测，每次拉取只经隧道测一下 1.1.1.1；
  IP 变了就发 TG（旧 → 新），并用 `watcher/boil_exit_test.py` 自动排一次不登录的 BOIL 测试（60–150 分钟后，挪到白天 10:00–22:00；
  systemd 一次性 timer `boil-exit-test-<号>-<出口>-<时间>`），节点照常用；节点从订阅里消失只发 TG，不会自己换别的节点（要人重新挑）。
  测试：先确认 BOIL 看到的 IP 是这个 IP（3 次，隔 10 秒），再用这个出口自己的浏览器（B 的备用 = Camoufox，B 自己的身份）打开活动页、
  过 Cloudflare、HTTP 进购物车页；自己的 profile / 端口 / 通行证文件（`data/boil_exit_test/`），不碰正在跑的抢购程序；BOIL 提醒窗口开着
  就不测，2 小时后再测；结果发 TG，也记在 `data/boil_exit_test/results.jsonl`。手动排：
  `python -m watcher.boil_exit_test --schedule --account b --exit tw26021 --ip 60.249.1.53 [--at "YYYY-MM-DD HH:MM"]`。
  每日出口检查对这两个出口认的是拉取最后一次看到的 IP（`exit_check.followed_ips`），不是写死的。TG：09:20 那次发每日小结，改了东西时发（03:20 那次只记日志）。
  **任何失败马上发 TG，半夜也发**（订阅拉不下来 / 空的 / 3 天内到期 / 流量超过 90%、新配置换不上、出口测试不通过、程序本身出错）；同一个问题
  12 小时内不重复（`problem_repeat_hours`），好了再发一条 ✅。订阅拉不下来或是空的会提醒找朋友要新的订阅地址。
  （12-21 09:22 订阅里 TW-4789 变了，新配置临时文件叫 `config.new`，xray 按扩展名认格式、不认，每 6 小时失败一次，
  连续 5 天没人知道，12-26 BOIL 叫醒时 B 号出口是死的；现在临时文件叫 `config.new.json`。）
  每次结果记在 `data/tw_sub/history.jsonl`，用来看订阅一般什么时候变。
- **每日出口检查（2026-12-26 起，用户）**：`exit-check.timer` 每天 06:10（04:00 各出口换 IP 之后）跑 `watcher/exit_check.py`
  （config `exit_check`）：每个 SOCKS 出口真的经隧道发一个请求到 Cloudflare 的 trace 页（抢购线和 DMIT 用
  `challenges.cloudflare.com`，BOIL 探寻组的钥匙只放行 BOIL，用 `cloud.boil.network/cdn-cgi/trace`，不登录、不开 BOIL 页面），
  一个一个来、隔 1 秒，一天约 30 个请求。查：通不通、抢购线是不是 IPv4（IPv6 备用必须是 IPv6）、固定 IP 的出口
  （`expect_ip`：nexkr = 218.50.130.172；tw61 到 01-02 为止）IP 对不对、有没有两个 BOIL 账号用到同一个 IP。
  有问题的 5 分钟后再查一次，还不行就发 TG；全部正常只记日志，结果写在 `data/exit_check.json`。
  抢购程序自己每分钟只看本地端口（xray 的端口隧道死了也照样开着，12-26 tw61 就是这样），所以要这一项真的走一趟。
  手动：`.venv/bin/python -m watcher.exit_check --list`（列出会查哪些）/ `--no-notify`。
- **抢购时停语音服务（2026-12-17 起，用户）**：newbox104 上的语音服务 `stt-gw`（约 2 GB）在抢购时停掉，给各账号的浏览器腾内存，
  抢完再开回来，两次都发 TG（🔇 / 🔊）。由 `boil-voice-guard.service`（`watcher/voice_guard.py`，config `voice_guard`）负责，
  只读警戒窗口文件和各账号的状态文件（账号把手上的开抢链接写进状态的 `armed`），不碰 BOIL。
  - 停：出现新的开抢信号，即警戒窗口开始（公告、活动页目标卡没货等），或任何账号拿到开抢链接。
  - **抢购完成**（不管抢没抢到）：没有账号在下单，而且这一场出现过开抢链接的话，所有账号手上的链接都没了（买到了、
    没货后每秒再开、开满 1 分钟（`rush_seconds`）放弃了，或账号已买齐）；一直没出链接（只有公告）就等警戒窗口到点结束。
  - 最多停 `max_minutes`（15 分钟；黑五整场不到一分钟就抢完了），到点有账号正在下单就再多等最多 3 分钟。
  - 这一场已经见过的信号（还没结束的同一个窗口）不会再停一次；之后的新信号（下一个整点放货、重新发的链接）会再停。
  - 本来就没在运行的语音服务不会被它开起来；守护进程退出时，如果语音是它停的，会先开回来。

手动命令（不需要 xvfb）：

```bash
.venv/bin/python -m watcher.boil_autobuy --check-login        # 登录并显示余额
.venv/bin/python -m watcher.boil_autobuy --account b --check-login   # B 号
# 只用公开在售的正价商品测试；--cycle 指定该商品有的周期
.venv/bin/python -m watcher.boil_autobuy --dry-run-url "https://cloud.boil.network/cart.php?a=add&pid=457" --cycle quarterly
.venv/bin/python -m watcher.boil_autobuy --tos-probe-url "https://cloud.boil.network/cart.php?a=add&pid=457" --cycle quarterly
```

`--dry-run-url` 走到结账页就停下并清空购物车；`--tos-probe-url` 会真的提交结账，但不勾服务条款，
WHMCS 会拒绝（“您必須同意我們的服務條款”），不会建单。2026-11-11 两项都在 PID 457（HKT 300Mbps，
季付 $63 + 设定费 $3 = $66）上通过，账户服务和账单都没有新增。

2026-11-26 黑五盲盒（PID 553，约 1 分钟卖完）的时间线、没买的原因、黑五专用抢购设计（整点冲刺、
预告加速，未实施）和对 SeedNet / 日美抢购的启发，见 `docs/boil-blackfriday-2026.md`。

**BOIL 的坑（2026-11-11）**

- 加值页同时有“餘額上限 $2,000.00”和“目前餘額”，读余额要认“目前餘額”。
- 配置页的带宽升级选项带“+ $98.00 USD 設定費”，必须选不加价的那个。
- 生肖款（马年 HiNet）后来不在任何公开分组里显示了，当时是频道发 festive-offer 链接卖的。
- 单次充值上限 $999、下限 $3。
- 商品直链 `/store/<分组>/<商品>` 会 302 到 `cart.php?a=confproduct&i=0`，网址和页面里都没有 PID。
  2026-11-24 前的程序要从跳转里取 PID，取不到就悄悄丢掉，TG 发的商品直链因此全被忽略；现在直接用直链下单。
- 2026-11 改版后 SeedNet 普通款搬到了 `store/taiwan-home-broadband`（11-24：月 $38、季 $108、年 $428，
  说明写“動態 PPPoE IP”）；旧的三个台湾分组仍在。
- 优惠码无效时购物车页显示黄色提示“您填寫的優惠代碼並不存在。”（`.alert-warning`）；页面上还有一个隐藏的
  `.alert-danger`（密码长度提示），不是优惠码的结果。

**FAC 的坑（2026-11-08）**

- 登录页和购物车都有 Cloudflare Turnstile。用 Playwright 启动的 Chromium（再加上伪装成
  Windows 的 UA）会被当场判失败，真人在 VNC 里点也没用。直接启动一个普通 Chromium（真实 UA、
  不带自动化参数），只通过 `127.0.0.1` 的 CDP 端口连上去控制，Turnstile 自己就显示 Success。
  不要监听浏览器 console：Cloudflare 的脚本会探测它。
- 关浏览器要走 CDP `Browser.close`。`systemctl kill` 会把整个进程组一起杀掉，刚登录的
  cookie 还没落盘就丢了。
- 购物车 Turnstile 的回调用延迟的 `set('captcha', token, false)` 存 token，而页面在每个
  Livewire 请求成功后都会 `turnstile.reset()`。所以结账前任何一次往返（删除商品、优惠码）
  之后，都要等新 token 再点 Checkout。
- 别改 `use_credits`：实时 `set` 会触发一次往返、重置验证码，之后点 Checkout 不发请求；
  改成延迟 `set(..., false)` 能发出去，但服务器一直不回、也不建订单。
- Livewire 的更新地址是 `/paymenter/update`，不是 `/livewire/update`。
- 结账请求出现过 40 秒以上都不回的情况。点 Checkout 后 20 秒还没回应，就先发 TG 让用户马上
  手动去买或付款（先看账单页，有新账单就付那张，别再下一单）；程序最多等 90 秒，超时就去
  `/invoices` 看有没有新账单；下一轮下单前也会先查一次，防止重复下单。
- 正常情况下结账时就直接用余额付掉了，没有单独的付款步骤。如果账单建好了却没付清，程序先发
  TG（附付款链接），再去 `?pay=1` 付款页找写着余额的选项点 Pay Now，最后再发一条付款结果。
  这个余额付款页只在余额为 0 时见过（只有 PayPal、USDT 等网关，没有余额选项），所以这一步
  没实测过；找不到余额选项就不点，直接通知用户手动付。
- 金额格式是 `$1.020,00`（点是千分位，逗号是小数点）。
- 商品页必填 hostname；一个时长的选项文本形如 `年付 - $990,00 + $30,00 Setup fee`。
- 测试单只能用公开在售的正价商品；隐藏商品外面搜不到，在上面下测试单太显眼（用户要求）。
- 登录：`paymenter_session` 2 小时，`paymenter_remember` 30 天，访问时会用 remember 自动续上
  session，所以不需要每隔几分钟“活动”一下。在别的设备登录不会把程序挤掉（Laravel 默认行为，未实测）；但点“退出登录”会让
  所有设备的 remember 失效（Laravel 会换 remember token），程序下次检查或下单时会自己重新登录。

## YAML 规则 Provider

`config.yaml` 内含 CSS 示例。规则引擎支持：

- CSS：`{type: css, selector: ".price"}`，可加 `attribute: href`；
- XPath：`{type: xpath, expression: ".//span[@class='price']/text()"}`；
- Regex：`{type: regex, pattern: "Stock: (?P<value>\\d+)"}`；
- JSONPath：`{type: jsonpath, expression: "$.price"}`。

字段可以使用 `transforms: [strip, lower, int, float]`。`item_rule` 先提取商品项，
`fields` 再相对每项取值；缺少明确 `available` 时，可配置 `soldout_rule`，有数字库存时
也可仅提供 `stock`。URL 会相对 `catalog_url` 补全。

## 测试

```bash
.venv/bin/python -m unittest discover -v
```

测试不访问真实商家，也不调用 Telegram。当前完整测试集为 200 项，覆盖首次基线、新
SKU、补货、售罄、库存数字变化、价格/付款周期/名称变化、下架、抓取失败保留旧状态、
布尔库存不伪报数字变化、Misaka 的全球目录与港台日分层策略、九个内置 Provider 的发现与
完整目录保护、DMIT 调度/进程/超时隔离、Telegram API 错误脱敏，以及四种规则解析。

## systemd 服务

[`deploy/vps-stock-watch.service`](deploy/vps-stock-watch.service) 使用当前正式项目路径
`/root/projects/vps-stock-watch/vps-stock-watch`，并只允许服务写入项目的 `data/`。DMIT 的
headed Chromium 回退还需要系统安装 `xvfb` 和 `xauth`；
[`deploy/20-memory-guard.conf`](deploy/20-memory-guard.conf) 为同一服务设置 800M soft limit
和 900M hard limit，并委派 memory controller。应用会在支持 `DelegateSubgroup` 的新
systemd 或不支持该指令的旧 systemd 上，都把 watcher 放入叶 cgroup；DMIT 扫描使用独立
临时子 cgroup，其 700M soft limit 与 800M hard limit 由 `config.yaml` 控制；扫描超时或 OOM 只清理该轮
浏览器，不会停止 watcher 主循环。
Chromium 位于 unit 指定的共享路径：

```bash
PLAYWRIGHT_BROWSERS_PATH=/root/projects/vps-stock-watch/vps-stock-watch/.playwright-browsers \
  /root/projects/vps-stock-watch/vps-stock-watch/.venv/bin/playwright install chromium
```

Playwright/Chromium 只在目标站点阻挡普通 HTTP 时使用；当前主要用于 DMIT 的 Cloudflare
回退，其他可由公开 API 或服务端 HTML 完整获取的 Provider 不会启动浏览器。部署前检查
unit 中的项目路径，然后安装并启用同一个服务：

```bash
sudo cp deploy/vps-stock-watch.service /etc/systemd/system/
sudo install -d /etc/systemd/system/vps-stock-watch.service.d
sudo cp deploy/20-memory-guard.conf /etc/systemd/system/vps-stock-watch.service.d/
sudo systemctl daemon-reload
sudo systemctl enable --now vps-stock-watch.service
```

### 搬到另一台机器（2026-11-28：从 1 GB 的 AWS 香港搬到 8 核 / 8 GB 的洛杉矶机器）

1. 新机器：同样的路径；用旧机器 `pip freeze` 的版本建 `.venv`；`playwright install --with-deps chromium` 装**同一个 Chromium build**（BOIL 的 `cf_clearance` 认 UA，版本一样旧通行证才能接着用）；装 `xvfb`。
2. 拷 `/etc/systemd/system` 里正在用的 unit（含 drop-in），以及 `boil-egress` / `dmit-egress` 的 key 和 known_hosts。先只启动两条隧道，核对出口 IP 和旧机器一致。
3. 挑整点以外、抢购没在等货的时候：旧机器 stop + disable 全部服务（`fac-tg-watch` 一定要先停），打包 `data/` 和 `.env` 留作备份，拷到新机器，再 enable --now。**两台绝不能同时跑**：Telegram 用户 session 会被作废，请求量也会翻倍。
4. 检查：每个 provider 第一轮成功，`fac-tg-watch` 登录成功，FAC 没报登录失效，BOIL 启动后 TG 收到「✅ BOIL 已启动」，nodeseek 正常抓取。

## 当前限制

- NexKr 公共 API 和 DMIT HTML 都只公开布尔库存，不提供具体数量。
- Blossom Host 的公开 catalog 提供每个 plan 的布尔状态和整数库存，Provider 监控完整
  `plans` 和独立 residential beta offer；若未来字段缺失，不会猜测库存数字。
- BOILCLOUD 当前没有公开 catalog API；Provider 依赖公开 WHMCS 分类 HTML、首页导航和
  sitemap。后台从未公开链接的草稿无法枚举，但所有公开导航分类、公开测试商品和未来
  新增到这些 discovery 入口的分类都会自动进入扫描。
- NexKr 未返回的真正后台草稿无法从公开前端发现。
- DMIT 是否需要浏览器取决于部署 IP 的 Cloudflare 判定；当前环境需要 Xvfb + headed
  Chromium 降级，且挑战策略变化后仍可能失败。失败会安全保留旧状态。
- 第一版状态是单个原子写入的 JSON，适合单进程个人监控，不支持多个实例同时写入。
