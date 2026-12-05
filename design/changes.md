# 改动清单(第二版,2026-12-05)

对照 [mock-v2.html](mock-v2.html) 的 Sidebar 布局,截图是 [screens/v2-02-main-sidebar-light.jpg](screens/v2-02-main-sidebar-light.jpg)。

用户定的:**保留现在的侧栏布局和现在的配色,只清理标签。** 第一版(去掉颜色、灰色描边标签)被否定了,原话是没有颜色让人犯困、
没看到体验改进、也不更干净。第一版的清单在 [changes-v1.md](changes-v1.md),样稿在 [mock-v1.html](mock-v1.html),只留作参考,不要照着做。
手机版现在不做。

**这份清单只是设计结论。用户说了:没有他发话,不要改代码。** 什么时候实现、实现哪几条,等他说。

选择器和函数名是 2026-12-05 那版 `pgthreads/static/` 里的,动手前先 grep 确认还在。

## 已定,可以做

### 1. 侧栏每行:四个标签加一行灰字(`renderSidebar`,`.topic`、`.badge*`)

- 标签只有四种,固定顺序:`patch`、`committer`、`you`、area。没有的不出,一个都没有时这一行不渲染。
- 标签放在灰字行下面单独一行(`.tags`),不再跟在标题文字后面,这样标题折行时标签不会被甩到下一行。
- 颜色每种只有一个意思,浅底深字,不用实心色块:
  `patch` 绿(`--patch-bg: #dafbe1; --patch-fg: #1a7f37`),`committer` 琥珀(`#fff1cc`、`#7d4e00`),
  `you` 紫(`#ecdfff`、`#6639ba`),area 灰(`#eaeef2`、`#57606a`)。深色模式的值在 `mock-v2.html` 的 `:root` 里,直接抄。
- 删掉 `.badge.cf`(蓝色 `CF`)和 `.badge.open`(无文字的数字)。`.badge.patch`、`.badge.mine` 换成上面的 `.tag.patch`、`.tag.you`。
- 标题行只放主题。有 BUG 编号时,主题当标题,编号写进灰字行开头(`#19981`),原来的 `.s` 那行去掉。
- 灰字行 `.m`:`#19981 · 9 replies · 18m ago`,后面按有无追加:
  - `1 open comment`(来自 `t.open_threads`,注意单复数)
  - `CommitFest 7800, needs review`(来自 `t.cf`,只写最新一条)
  - `commit c0b8b3f, back-patched to 14`(只陈述事实,不写 fixed)
  - 没有回复写 `no replies yet`。`t.reporter` 从这行拿掉。
- `.topic .m` 去掉 `white-space: nowrap`,让它能折到第二行;字号从 11px 提到 12px。

### 2. 筛选条和标签用同一套词(`index.html` 里的三个 `.check`,`renderSidebar`)

- 三个复选框(`#only-noreply`、`#only-patches`、`#only-mine`)换成一行 `Show only` 加四个胶囊按钮:
  `patch`、`committer`、`you`、`no reply yet`。没点时是描边灰字,点亮后和对应标签同色(`no reply yet` 点亮是灰底)。
- `#count` 只在筛选或搜索生效时显示(`3 of 268 threads`),平时不显示。

### 3. 需要后端加的三个字段

`/api/topics` 每行现在没有下面三样。没加之前先只出 `patch` 和 `you` 两个标签。

- `committer`(布尔):线程里有没有 committer 发过信。需要一份 committer 地址或名字的清单。
- `area`(字符串或空):属于哪块代码,判断不出就给空。
- `commits`(数组,`{sha, branches}`):对上的提交和回补到的最老分支。

### 4. 首页右侧:功能卡片(`renderHome`)

用户看了 [mock-v3.html](mock-v3.html) 的首页后说这个作为帮助是合理的("make sense for helper")。截图 [screens/v3-01-home.jpg](screens/v3-01-home.jpg)。

- 去掉 "268 threads… 40 have no reply…" 那句和重复的同步横幅。
- 六张卡片,每张一个小示意图、一句话、一个落到真实线程上对应功能的链接:读线程、逐行评补丁、比较两个版本、
  让 agent 评审或写修复、把评论变成回信、用链接或 bug 号打开旧线程。文案和样式照抄 `mock-v3.html` 的 `.feat`、`.card`、`.th`。
- 卡片上面一行"接着上次"(`.resume`):有本地评论还没进回信的线程,一个按钮回去。没有这样的线程就不显示。

## 用户否定的,不要做

- **线程页顶上的三步路径 Read、Review、Reply**(`mock-v3.html` 里的 `.steps`)。用户指出这不是 PostgreSQL 今天的做法。
  确实不是:线程不是一条线,多数回信根本不涉及补丁,补丁一版一版来,读、评、回是来回循环的。
  所以 Thread 和 Patches 两个页签保持原样,它们是两个地方,不是两个步骤。
- 把 `Generate email` 从对话框改成第 3 步整页,也随之不做。
- 标"只在本机"的颜色和提示。用户说这本来就是本地工具。

## 样稿里一并画了,但用户没有单独点头的

这几处在他选的那张图里,属于小改。做之前最好问一句,或者单独一个提交方便撤回。

- 列表切换(bugs、hackers)和同步状态挪到顶栏:左边是分段按钮,右边是 `Synced 2h ago` 加 `Sync` 按钮,灰字,不用警告色。
- 右上角邮箱从蓝色改成灰色。
- diff 上方和回信处那两句可以关掉的提示(例如 "Click a line to comment on it.")。

## 没有定,先不做

来自第一版评审,用户还没看过或没表态。每条的细节在 [changes-v1.md](changes-v1.md) 对应编号下。其中凡是"去掉颜色"的部分都不要做。

- 同步进行时侧栏每 4 秒重画、计数一直跳(v1 第 2、3 条)。
- 点开线程时右侧先清空成 "Loading…"(v1 第 3 条)。
- 线程页标题下五行 CommitFest 把正文挤到下面(v1 第 4 条)。
- `Generate email` 按钮上没有说明的数字,文件头上的数字徽标(v1 第 7 条)。这和侧栏那个无字数字是同一类问题。
- 回信对话框一上来先问 "Did you send it?" 四选一(v1 第 9 条)。
- 窄窗口下 `.file-head` 里的路径被挤成一个字一行(v1 第 5 条)。这是个显示错误,和手机版做不做无关。
