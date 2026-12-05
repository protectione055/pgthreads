# The code around a patch

## More of a file, or any file

A diff shows three lines around each change. "More of this file" shows the
rest: the same file, with the changes in place and the lines between them
folded until you open them. "Open a file" shows any file of the tree at a
branch, tag or commit, also one the patch does not touch.

Nothing has to be installed for this. A patch names the exact version of each
file it was made against. pgthreads fetches the file from pg.ddx.io at master
and, if that is not the version, at the last commits that changed it, and
keeps it on disk. For a later patch of a series it applies the earlier ones
first. When no version fits, it shows the file as it is on master and says so.

With a local clone of PostgreSQL, `--repo ~/postgres` reads the files from it
instead. This is the only thing that needs git.

## Definitions, callers and callees

Click a name in C code, in a patch or in an opened file. You see where master
defines it, its signature, what calls it and what it calls. Click one of those
to open that file at that line. A caller opens where it makes the call.

The answer is one request to the code index of pg.ddx.io, sent when you
click. It comes with up to 8 callers. When there are that many, pgthreads asks
the MCP server of pg.ddx.io for the whole list (up to 100) and fills it in.
That is a read-only question, and the only time pgthreads sends a POST
request anywhere.

The index counts a comment that names the function as a caller, so check the
ones that matter. The calls a function makes are read from its own code.
