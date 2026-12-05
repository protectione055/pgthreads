# pgthreads 界面评审:哪里让人紧张或分心

看的是 2026-12-05 跑在 `localhost:8766` 的 0.6.0,数据是真实的 pgsql-bugs(268 个线程)和正在同步的 pgsql-hackers。
桌面 1280×800,手机 375×812。截图在 [screens/](screens/)。按"对专注的伤害"从大到小排。

## 1. 侧栏每一行都在用实心彩色徽标喊话

截图:[now-01-home-desktop.jpg](screens/now-01-home-desktop.jpg) 左栏。

- 268 行里 181 行至少有一个徽标,绿色实心的 `patch` 出现在 164 行(61%)。大多数行都有的东西不是信号,却是整栏最亮的颜色。
- 第一行同时有四个:绿 `patch`、蓝 `CF`、紫 `you`、琥珀色的 `1`。四种饱和色挤在标题后面,比标题本身还抢眼。
- 琥珀色的 `1` 没有文字,只有悬停才有提示(`open comment threads`)。琥珀色在别处是"警告"的颜色,所以它读起来像"这里有 1 个问题"。
- 徽标跟在标题文字后面,标题一长就单独掉到下一行(第六行 `dbase_redo…` 的 `you` 自己占了一行),每行的形状都不一样,眼睛没法顺着扫。
- 粗体给了 `BUG #19976` 这个编号,真正能读的主题反而是灰色小字。

## 2. 同一句琥珀色的"没读完,点 Sync"出现两次,而且一直在

截图:[now-01-home-desktop.jpg](screens/now-01-home-desktop.jpg) 左上角和右侧蓝边横幅。

"Synced 2 hours ago, but not all threads were read. Click Sync to go on." 用警告色写在侧栏最上面,首页又用横幅重复一遍。
它是常态(同步本来就慢),却被写成一件欠着没做的事。打开工具第一眼看到的是催促。

首页副标题 "268 threads on pgsql-bugs. 40 have no reply, 164 have a patch." 和侧栏的 "268 of 268 threads" 也是收件箱式的总数,没有一个能帮人决定先读哪条。

## 3. 线程页的正文被五行 CommitFest 挤到下面

截图:[now-02-thread-desktop.jpg](screens/now-02-thread-desktop.jpg),手机:[now-08-patches-phone.jpg](screens/now-08-patches-phone.jpg)。

- 标题下面是五行蓝色链接,每行带一个描边状态标签(绿的 Committed、Ready for Committer,灰的 Needs review)。其中四条是旧条目。
- 桌面上第一封信从屏幕 40% 的位置才开始。手机上这五行占满整个首屏,标签页和正文都看不到。
- `Refresh thread` 按钮悬在这一块的右侧中间,没有对齐任何东西。

## 4. 颜色没有固定的意思

- 绿色同时表示:有补丁(侧栏徽标、附件 chip)、我的信(整封信绿边绿底,见 [now-03-thread-mymail.jpg](screens/now-03-thread-mymail.jpg))、`you` 标签、Committed、resolved、sent、diff 里的新增行。
- 紫色在侧栏是 `you`,在评论里是 agent。
- 琥珀色是未解决评论数、`open` 标签、同步没读完、被高亮的行。
- 页面上最重的颜色给了"我自己写的信",那恰好是最不需要再看的一封。

## 5. 页面会自己动

- `setInterval(poll, 4000)`,每 4 秒问一次。同步进行时侧栏整栏重画。我在 hackers 页签上看了 9 秒,状态文字从 "placed 25 of 670" 变成 "29 of 670",列表从 23 行长到 27 行(截图 [now-10-syncing-dark.jpg](screens/now-10-syncing-dark.jpg))。数字在视野边缘一直跳。
- 点开一个线程,右边先清空成一行 "Loading…"([now-11-loading.jpg](screens/now-11-loading.jpg)),再整页换上来。每次切换都闪一下白。
- 跳到某条评论时有 3px 琥珀色外框闪 2.5 秒(`.thread.flash`);操作成功弹绿色 toast,带阴影,停 3 秒。

## 6. 评审补丁时,到第一行 diff 之前要过九层

截图:[now-04-patches-comment.jpg](screens/now-04-patches-comment.jpg)。

标题、五行 CommitFest、标签页、Patch set 和 Changes since 两个下拉、两个按钮、蓝边横幅、文件导航、整体评论框、提交信息框,然后才是代码。1280×800 下首屏看不到一行 diff。
`Generate email` 是全页唯一的实心蓝按钮,上面还挂着一个没有说明的 `2`。

## 7. 手机上基本不能用

- 侧栏被限制在 220px 高,筛选控件就把它占满了,首屏一个线程都看不到([now-07-home-phone.jpg](screens/now-07-home-phone.jpg)),要在这个小框里再滚。
- 文件头里的路径被挤成一个字一行,一个文件头有 500px 高([now-09-filehead-phone.jpg](screens/now-09-filehead-phone.jpg))。
- 线程页首屏全是 CommitFest(见第 3 条)。

## 8. 字太小,深色模式下徽标看不清

- 侧栏的灰字行是 11px,邮件正文是 13px 等宽、行宽放到 980px。读长信费眼。
- 深色模式下徽标是白字压在亮绿(`#3fb950`)和亮紫上,对比度约 2.5:1([now-10-syncing-dark.jpg](screens/now-10-syncing-dark.jpg))。

## 9. 回信对话框一上来先问四选一

截图:[now-06-email-dialog.jpg](screens/now-06-email-dialog.jpg)。

"Draft #2 … was not seen on the list yet. Did you send it?" 配四个一样重的按钮(Show it、Yes, mark as sent、Check the list、No, discard it),排在要做的事(挑评论)前面。
每条评论右边还各有一个 `Mark as sent`,加上 `in draft #2`、`resolved` 标签。人是来写回信的,先被问了一道题。

## 没能在真实界面上看到的

出错状态我没有触发(不想为此去断网或反复点 Sync)。从 `style.css` 看:侧栏是红字红框(`.sync.bad`),首页是红字红框(`.error`),请求失败还有一个停 9 秒的红色 toast(`.toast.bad`)。同一个失败会在两到三处同时变红。
空状态(还没同步)只有一句 "No threads yet.",没有说下一步点哪里、要等多久。
