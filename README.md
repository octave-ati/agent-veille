# agent-veille

The collector for a weekly veille, a reading list on AI agents, data engineering, AI crypto trading and finance data stacks.

It doesn't choose anything. Every day it gathers candidate items from about 60 sources and commits them to `candidates/YYYY-MM-DD.json`. Once a week, a Claude scheduled run reads those files, reads the finalists in full, and writes the edition.

## Files

| File | What it is |
|---|---|
| `sources.json` | Topics (A to G) with their keywords, and every source with its tier and type |
| `collector/collect.py` | The collector, using Python's standard library only |
| `.github/workflows/collect.yml` | Runs daily at 17:17 UTC; also runs by hand or for a backfill |
| `candidates/` | One JSON file per day: candidates, per-source depth and errors |
| `backfill-request.json` | Committing a change to this file starts a backfill for its date range |

## Candidate file format

Each file holds:

- **`items`:** each item has an `id` (arXiv ID, repository and tag, or normalised URL), `title`, `url`, `published`, `source`, `tier`, `topics`, `votes`, `comments`, `discussion_url` and `excerpt`.
- **`sources`:** per source, whether it worked, how many items were kept, the oldest and newest item dates it returned, and whether it looks **frozen** (no new item in 30 days).
- **`errors`:** sources that failed in this run.

Vote counts are as observed when the file was generated. In backfill files they're later than the day the item appeared.

## Running it

- **Daily:** automatic.
- **By hand:** Actions → collect → Run workflow, with no dates.
- **Backfill:** Actions → collect → Run workflow, with a start and end date. Or edit `backfill-request.json` and commit it. Its optional `only` list collects just those sources and merges them into the existing files; without it, a backfill replaces the files for its dates.
- **Check sources:** `python collector/collect.py --validate`

## Limits

- **Backfills:** many RSS feeds keep only their latest posts, so a backfill can miss older items. Each file's `sources` section shows how far back every source reached.
- **Reddit:** often blocks requests from cloud runners. When it does, the failure appears in `errors`.
- **Scheduled runs:** GitHub disables them after 60 days without repository activity. The daily commit counts as activity.

## Credits

Parts of `collector/collect.py` are adapted from [joyce04/ai-curation-skills](https://github.com/joyce04/ai-curation-skills) (MIT licence). See `NOTICE`.

## Weekly-read sources

Some sites refuse requests from GitHub's servers (Substack, Reddit) or have no working feed (Uber, DoorDash, Coinbase, QuestDB). They are listed in `sources.json` with `"type": "weekly_read"`. The collector does not fetch them; it records them in each day's `sources` block, and the weekly curation run reads those pages directly.
