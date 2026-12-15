# fifth-figure-scheduler

Posting clock for a daily Reel. The videos (release `media`) and the texts and times (`queue.enc`) are
encrypted; nothing here is readable without the key, which only the workflow has.

- `clock.yml` runs when cron-job.org calls it (and on backup GitHub crons). If a night is due, it decrypts
  that night's video, puts it on this repo's GitHub Pages under a random name just long enough for Instagram
  to fetch it, takes it down again, and publishes the Reel at its slot.
- `posted.json` is the ledger of what went out.
