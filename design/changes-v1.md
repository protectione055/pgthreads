# 把现有界面改成样稿:改动清单

对照 [mock.html](mock.html)。按"对专注感的帮助"从大到小排。选择器和函数名是 2026-12-05 那版 `pgthreads/static/` 里的,
另一个会话在同时改这些文件,动手前先 grep 确认还在。样稿里的 CSS 可以直接抄,类名在每条里写了对应关系。

## 先说需要后端配合的三个字段

`/api/topics` 每行现在有 `has_patches`、`mine`、`cf`、`open_threads`、`replies`、`mtime`,没有下面三样。没有它们,第 1 条只能做一半。

- `committer`(布尔):线程里有没有 committer 发过信。需要一份 committer 地址或名字的清单。
- `area`(字符串或空):属于哪块代码。判断不出就给空,界面不显示。
- `commits`(数组,`{sha, branches}`):对上的提交和回补到的最老分支。界面只照写 "commit c0b8b3f, back-patched to 14"。

## 1. 侧栏每行:四个标签加一行灰字(`renderSidebar`,`.topic`、`.badge*`)

- 标题行只放主题,不再往 `.n` 里塞徽标。有 `t.title`(BUG 编号)时,主题当标题,编号挪到灰字行开头写成 `#19981`。现在的 `.s` 那行去掉。
- 灰字行 `.m` 改成:`#编号 · N replies · 18m ago`,后面按有无追加 `1 open comment`(来自 `t.open_threads`,带单复数)、
  `CommitFest 7800, needs review`(来自 `t.cf`,只写最新一条)、`commit c0b8b3f, back-patched to 14`。没有回复写 `no replies yet`。
  `t.reporter` 从这行拿掉,线程页里有。
- 新增第三行 `.tags`,固定顺序 `patch`、`committer`、`you`、area,没有的就不出。一个标签都没有时这行不渲染。
- CSS:删掉 `.badge.patch`、`.badge.cf`、`.badge.mine`、`.badge.open` 四条实心色规则,加样稿里的 `.tags`、`.tag`、`.tag.you`。
  `.topic .n` 从 600 降到 500、13px 升到 14px,`.topic .m` 从 11px 升到 12.5px,并去掉 `white-space: nowrap`(让它能折两行)。
- 选中行 `.topic.on`:背景换成 `var(--bg)`,左边 2px 强调色。

## 2. 同步状态:一行灰字,不用警告色(`syncText`、`renderSync`、`homeSync`,`.sync*`)

- `#sync` 从搜索框上面挪到列表页签那一行的右边,样子是 `Synced 2h ago · Sync`(灰字加一个链接式按钮)。
- `syncText` 的文案换成样稿 States 画面里那六句。"not all threads were read" 那句改成 `41 threads still to read · Continue`,不再给 `part` 类。
- 同步中不显示 "placed 25 of 670" 这种每 4 秒变一次的数字,改成一句固定的 `Reading new mail on pgsql-hackers` 加一条 2px 细进度线,数字放进 `title`。
- 删掉 `.sync.part { color: var(--warn) }`。`.sync.bad` 去掉红框,改成样稿的 `.problem`(正常字色,左边 2px 暗黄线),下面跟一句灰字说缓存还在。
- `homeSync()` 不再在首页重复同一句,首页只在出错时显示一次。
- `#count` 只在筛选或搜索生效时显示(`12 of 268 match`),平时隐藏。

## 3. 页面不自己动(`poll`、`route`、`renderTopic`,`.thread.flash`、`.toast`)

- `poll()`:列表有变化时不直接 `renderSidebar()`。如果用户正开着一个线程,或侧栏滚动位置不在顶部,只在列表顶上放一行
  `4 threads have new mail · Show`,点了才重画。只有在首页且侧栏在顶部时才直接重画。
- `route()` 切线程时不要先把 `#main` 换成 "Loading…"。旧内容留着,给 `#main` 加一个 `aria-busy` 和 0.6 的不透明度,新内容好了再整体替换。只有第一次(没有旧内容)才显示占位。
- `.thread.flash`:3px 琥珀色外框改成 `background: var(--raise)`,1.5 秒后去掉,不加动画。
- 成功的 toast("Thread is up to date.")去掉,改成更新原处的灰字("read just now")。出错的 toast 保留,去掉阴影,背景用 `var(--bg)` 加边框。

## 4. 线程页标题区压到四行(`renderTopic`,`.statusline`、`.cfline`、`.tabs .badge`)

- 结构改成:面包屑(`pgsql-bugs · BUG #19981`,右侧是 `Open in the archive` 和 `Read again` 两个灰色链接)、`h1`、
  一行灰字(`Reported by … · 9 replies · last mail 18m ago`)、四个标签、状态块。
- `Refresh thread` 按钮改名 `Read again`,变成面包屑右侧的链接式按钮,不再占 `.bar` 的右半边。
- CommitFest:`d.cf.map(...)` 只渲染最新的一条,写成 `CommitFest 7812, needs review`,其余收进 `2 earlier entries`,点开才列。
  状态不再用 `.tag.ok` 和 `.tag.warn`,就是普通文字。
- 有提交时在 CommitFest 上面加一行 `Commit c0b8b3f, back-patched to 14`。
- 有本地评论时加一行 `You have 1 open comment on v3 and 2 comments not sent yet`。
- 标签页去掉 `.badge`,写成 `Thread · 10 mails`、`Patches · 3 versions`。

## 5. 手机布局(`@media (max-width: 800px)`、`.file-head`、`table.diff`)

**暂缓(用户 2026-12-05 定):现在不做手机版,这一条先不实现,设计留在这里和 `mock.html` 里,以后要做时直接用。**
实现其他各条时跳过本条即可。唯一建议顺手做的是 `.file-head` 的换行修正,它在窄的桌面窗口里也会出问题。

- 现在的规则把侧栏压成 220px 的小框,删掉。改成样稿的做法:860px 以下列表和线程是两屏。`#/` 只显示侧栏,`#/t/...` 只显示 `#main`,
  顶栏左边出现 `‹ Threads` 回列表。可以在 `route()` 里给 `<html>` 设 `data-screen="list|thread|patch"`,CSS 按它切。
- `.file-head` 加 `flex-wrap: wrap`,`.path` 加 `min-width: 0; flex: 1 1 220px`,手机上 `flex-basis: 100%`。现在路径会被挤成一个字一行。
- diff 在手机上只留新行号一列(34px),`tab-size: 2`。
- 文件导航 `.filenav` 在 1000px 以下收成一行 `3 files in …`,点开才展开。

## 6. 读信:一栏,不要盒子(`tabThread`、`mailBody`,`.mail*`、`.chip`)

- `.mail` 去掉边框和圆角,信之间用 26px 留白加一条细线。`.mail-head` 去掉灰底。整栏 `max-width: 760px` 居中。
- `.mail-body pre` 从 13px/1.5 改成 13.5px/1.65,`max-width: 78ch`。仍用等宽字体(见取舍)。
- 自己的信:删掉 `.mail.mine` 的绿边和 `.mail.mine .mail-head` 的绿底,只在名字后面放 `.tag.you`。
- committer 的信在名字后面放 `.tag`(`committer`),和侧栏用同一个样式。
- `.avatar` 圆形首字母去掉。`report` 从 `.tag` 改成灰字。
- 附件 `.chip.patch`(绿边绿字)改成样稿的 `.att`:一行文件名加一个 `Review` 链接。
- 线程末尾那句改成一条下一步:`End of the thread. The latest patch is v3, posted by you 2h ago. Review v3`。

## 7. 补丁评审:更快看到代码(`tabPatches`、`fileBlock`、`threadBox`、`commentEl`)

- 进入 Patches 页签时默认收起侧栏(给 `<html>` 设 `data-side="closed"`),顶栏有 `Show list` 可以拿回来。标题用小号(17px),标题区只留面包屑和标题。
- 工具条合成一行:版本选择、`posted by you 2h ago, mail #9 · 3 files, +42 −1`、`Compare with v2`、右侧 `Copy a prompt for your agent`(链接式)、
  `2 comments not sent yet`(灰字)、`Generate email`(全页唯一的实心按钮)。`Generate email` 上的 `.badge` 数字去掉。
- "Posted to the list by …" 那条蓝边 `.banner` 并进工具条的灰字。`.banner.local` 保留,去掉左边色条。
- 文件头的 `.badge.open` 数字和 `.st`(modified 胶囊)去掉。`+72 −1` 用灰字,不用绿红。
- 文件导航每项两行:文件名,目录和 `+9 −1 · 1 open comment` 用小灰字。现在的 `direction: rtl` 截断去掉。
- `threadBox`:头部的 `.tag.warn`(open)和 `.tag.ok`(resolved)改成一句灰字 `Open comment on line 749`。
  已解决的收成一行 `Resolved · you: … · Show`,不画盒子。`#id` 去掉。
- `commentEl`:`.avatar.agent` 紫色方块和 `.tag.agent` 紫边去掉,agent 用普通 `.tag` 写 `agent`。`sentTag` 改成名字行里的灰字
  (`not sent yet`、`in a draft`、`sent in mail #9`)。
- `.addc`(悬停时的蓝色加号)保留,去掉实心蓝底,换成描边。
- `--hunk` 从蓝色换成中性灰。diff 的增删底色照样稿调淡。

## 8. 颜色和字号的底子(`:root`)

- 变量整体换成样稿的那一套。强调色只有一个(`--accent`),`--ok`、`--warn`、`--bad`、`--agent`、`--thread` 这几个变量可以删,
  用到的地方按上面各条改掉。绿和红只留给 diff(`--add`、`--del`、`--plus`、`--minus`)。
- `body` 从 14px 改成 15px/1.55。全站最小字号 12px。
- `button.link` 和次要链接用灰字加下划线,只有正文里的链接用强调色。
- 右上角 `#me` 从强调色改成灰字 13px。

## 9. 回信对话框(`emailDialog`、`pickRow`)

- "Did you send it?" 那一块连同四个按钮从最上面挪到最下面,写成一句灰字加三个链接:
  `An earlier draft from 1h ago has not shown up on the list. Show it · I sent it · Discard it`。`Check the list` 并进 `Show it`。
- 每行右边的 `Mark as sent` 去掉,放进草稿对话框里。行内的 `in draft #2`、`resolved` 标签改成灰字。
- 主按钮文字 `Generate draft` 改成 `Write the draft`。

## 10. 首页(`renderHome`)

- 去掉 "268 threads on pgsql-bugs. 40 have no reply, 164 have a patch."。
- 最上面放 `Where you left off`,最多三条:有未解决评论或未发评论的线程,加上最近读过的线程。
  "读到第几封"要新记一个本地状态(每个线程最后看到的信号),没有这个就先只列有本地评论的线程。
- 三步说明留着,MCP 那段收成一句加一个链接。
- 空状态(还没同步)用样稿 States 里的第一张卡:说明要读多久,以及可以边读边同步。
