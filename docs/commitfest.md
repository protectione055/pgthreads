# CommitFest

A thread shows its [CommitFest](https://commitfest.postgresql.org/) entry,
with its state.

pgthreads asks pg.ddx.io which entries track a thread:

- when you open the thread, at most once a day per thread,
- at the end of a sync, for the threads that carry a patch. A thread is asked
  about again only after it got new mail, and not twice a day, or after a
  week in any case.

Entries that a mail links to show up without asking.

A thread whose entries all say Committed leaves the list by itself, just like
one you marked committed. You find it under "set aside" on the left. "Put
back" brings it back and keeps it there.

## With `--source postgresql.org`

When pgthreads reads the archive pages of www.postgresql.org instead of
pg.ddx.io, there is nobody to ask. The entries then come from an index of
commitfest.postgresql.org that you build with a button (about 650 pages,
once).
