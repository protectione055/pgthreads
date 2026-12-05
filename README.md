# <img src="docs/img/logo.svg" width="36" height="36" alt="" align="top"> pgthreads

Review PostgreSQL patches from the mailing lists on your own machine. Read the
thread, comment on any line, try the patch in a container, and send your reply
from your own mail account.

![The patch review page: a diff from pgsql-hackers with a line comment](docs/img/review.png)

## Why use it

- **Try a patch in seconds.** One click starts a Docker container with the
  patch applied to PostgreSQL master, built with assertions, and a server
  running. You get a `docker exec ... psql` line to paste. Once the sandbox
  image is built, a small patch is ready in a few seconds.
- **Your comments are private until you send them.** Comments, drafts and
  your email address stay in a database file on your machine. Nobody sees a
  comment until you put it in a mail and send that mail yourself.
- **It never sends anything for you.** pgthreads cannot send mail and never
  posts to the lists. It writes the text of a reply, and you send it from your
  own mail client.

## Quick start

```
git clone https://github.com/Shihao-Zhong/pgthreads.git
cd pgthreads
bin/pgthreads serve
```

Open http://127.0.0.1:8765/, pick "bugs" or "hackers" at the top left and
click Sync. The list of threads is there within seconds. Click any thread to
read it right away. In the background, Sync reads the rest one thread every two
to three seconds, so a whole list takes about ten minutes the first time.
Later syncs only read what is new.

What you need:

- Python 3.8 or later. No packages, no build step, no account.
- Docker, only for sandboxes.
- git, only to clone this repository and for `--repo` (read source files from
  a local PostgreSQL clone).

Useful options for `bin/pgthreads serve`: `--port` (default 8765),
`--data-dir` (default `~/.pgthreads`, where the cache, your comments and your
settings live), `--list` to choose the lists (give it once per list), and
`--offline` to show the cache without contacting anybody.

### Or run it in Docker

```
docker compose up -d --build
```

Then open http://127.0.0.1:8765/. Your cache and comments live in a Docker
volume and stay when you run `docker compose down`. To use sandboxes from
there, build the sandbox image once:

```
docker compose exec pgthreads pgthreads sandbox image build
```

`compose.yaml` gives the pgthreads container the host's Docker socket so that
it can start sandboxes. Read [Security](#security) first. The details are in
[docker/README.md](docker/README.md).

## Review your first patch in five minutes

1. **Open a thread with a patch.** On the "hackers" tab, subjects that start
   with `[PATCH]` are a good bet. Once a thread is read, it gets a green
   "patch" label. You can also paste an archive link or a bug number into the
   search box.
2. **Read the patch.** Open the Patches tab. Each file of the patch is a diff.
   "More of this file" shows the code around the change, and a click on a
   function name shows where it is defined and who calls it.
3. **Comment on a line.** Hover over a line and click the `+` at its left.
   Write your comment and click Comment. You can reply to a comment and
   resolve it later.
4. **Try the patch.** Click Sandbox, then "Create sandbox". The first time,
   build the image (the dialog has a button, or run
   `bin/pgthreads sandbox image build`). It is about 1.2 GB and took under two
   minutes on an Apple Silicon Mac. When the sandbox is ready, copy the line
   it shows and run it:

   ```
   docker exec -it pgthreads-sb-1a2b3c psql
   ```

   The dialog also gives you a shell and the regression tests. Click Destroy
   when you are done.
5. **Write the reply.** Click "Generate email", keep the comments you want
   ticked, and click "Generate draft". pgthreads quotes the patch lines and
   shows the subject and the mail to reply to. Click "Copy text", answer that
   mail in your own mail client, paste, edit and send.

If you added your email address (top right), pgthreads later sees your mail in
the thread and marks those comments as sent. See
[docs/your-email.md](docs/your-email.md).

## Features

- **Threads from pgsql-bugs and pgsql-hackers.** Recent threads per list with
  reporter, replies, patch label and CommitFest state. Search them, or fetch an
  older thread by archive link or bug number. "Ignore" and "Mark committed"
  take a thread out of your list.
- **Line comments on patches.** Comment on any line or on a whole file, reply,
  resolve. "Changes since" compares two versions of a patch set.
- **Sandboxes.** A container per patch set, with the patch applied, built and
  a server running. Setup, commands and isolation are in
  [docker/README.md](docker/README.md).
- **The code around a patch.** The rest of a file, any file of the tree, and
  the definition, callers and callees of a function, without a local checkout.
  See [docs/code-context.md](docs/code-context.md).
- **Reply drafts.** Picked comments become a reply in the list's style,
  quoting the patch lines. Comments that went out are not offered again. See
  [docs/your-email.md](docs/your-email.md).
- **New mail.** The "you" tab lists the threads you wrote in and shows which
  ones got new mail. See [docs/your-email.md](docs/your-email.md#new-mail).
- **CommitFest.** Each thread shows its CommitFest entry. Threads whose
  entries are all committed leave the list by themselves. See
  [docs/commitfest.md](docs/commitfest.md).

In the commands of this README and of `docker/README.md`, `pgthreads` means
`bin/pgthreads` in your clone. In the Docker image it is on the path.

## Agents (optional)

pgthreads works without any AI. If you use an agent, it can join a review over
MCP. With Claude Code:

```
claude mcp add --transport http pgthreads http://127.0.0.1:8765/mcp
```

Any MCP client that speaks HTTP can use the same address.
`bin/pgthreads mcp` serves the same tools on stdin and stdout instead, from the
cache that `serve` keeps. The button "Copy prompt for agent" on the Patches tab
gives you a prompt to start with.

What an agent can do:

- read: `list_topics`, `get_topic`, `get_patch`, `open_thread`, `get_source`,
  `get_symbol`, `get_email_draft`
- write into pgthreads only: `post_review` (a summary and line comments),
  `reply`, `submit_patch` (a patch kept on this machine as a local patch set)
- sandboxes: `sandbox_create`, `sandbox_status`, `sandbox_exec`,
  `sandbox_destroy`

You stay in charge of what goes out:

- An agent's comments are labeled with its name and model.
- In "Generate email", agent comments start unticked. They go into a mail only
  when you tick them.
- `submit_patch` and `post_review` never reach the list. `sandbox_exec` runs
  commands inside the sandbox container only.

## How it reads the archive

pgthreads reads [pg.ddx.io](https://pg.ddx.io/), a public archive of the
PostgreSQL lists that welcomes automated readers. One search request says what
is new on a list. Each thread then comes as one mbox file with the original
mails, patches included. One more request per opened thread asks for its
CommitFest entries, at most once a day.

Its `robots.txt` asks for two seconds between requests and for whole threads
rather than single mails. pgthreads keeps to both. It waits and retries when
told to slow down (HTTP 429). By default it reads only when you click.
`--sync-interval N` makes it sync every N minutes.

It sends `User-Agent: pgthreads/<version>` and nothing about you. pgthreads
itself only ever contacts pg.ddx.io, www.postgresql.org and
commitfest.postgresql.org. Building the sandbox image downloads Debian
packages and the PostgreSQL source from GitHub inside Docker. When a patch
does not apply to the image's master, the sandbox fetches the newest master
from GitHub once, before the patch is copied in.

`--source postgresql.org` reads the archive pages of www.postgresql.org
instead, for when pg.ddx.io is down. That site's `robots.txt` asks crawlers to
stay out of the pages this needs, so use it sparingly.

## Security

- **There is no login.** The server listens on 127.0.0.1 only. It answers only
  requests addressed to localhost and refuses writes sent from other web
  pages. If you start it with `--host` on another address, anyone who can
  reach it can read everything and post comments, and pgthreads warns you.
- **A sandbox runs code from strangers.** Patches on the lists are code that
  nobody has reviewed yet. pgthreads builds and runs them only in the
  container: no network, no host directories, no Docker socket, all
  capabilities dropped, a non-root user, and limits on memory, CPU and
  processes. Disk use is not limited. Details are in
  [docker/README.md](docker/README.md#what-keeps-the-patch-in).
- **Running pgthreads itself in Docker** with `compose.yaml` gives the
  pgthreads container the host's Docker socket, so that it can start
  sandboxes. Anything that takes over that container can control the host's
  Docker. Leave the socket line out if you do not need sandboxes.

## Limits

- Only `.patch` and `.diff` attachments (also as `.patch.txt` or `.diff.txt`)
  can be reviewed. Others link to the mail in the archive.
- Sandboxes build on master. Files of a patch set meant for a back branch are
  left out.
- "Changes since" compares the text of two patch versions, not the trees.
- Whether a bug is fixed is not known, unless its CommitFest entry says so.
- pgthreads depends on the search and thread formats of pg.ddx.io. When they
  change, Sync says so and the cache keeps working.

## Status

pgthreads is young. The page, the HTTP API, the MCP tools and the files in
the data directory may change between versions.

pgthreads is not affiliated with the PostgreSQL project.

## Feedback

Please [open an issue](https://github.com/Shihao-Zhong/pgthreads/issues). Say what you clicked, what
you expected and what happened. The terminal where `bin/pgthreads serve` runs
often has the error.

## Tests

```
python3 -m unittest discover -s tests
```

They run offline, on pages saved in `tests/fixtures/`. The sandbox tests use a
fake in place of Docker.

## License

PostgreSQL License. See [LICENSE](LICENSE).
