# Timeline mode

Read when the user asks how a topic changed over time ("how has opinion of X shifted this year", "X over the last 12 months"), or passes `--timeline`. A long window alone does not select this mode: one search over a year spends the same result budget as a month, but a user who only wants older material has not asked for periods.

## Run

Follow the research runbook as usual, with one plan for the whole window, and add:

- `--timeline=N` - split the window into N equal periods, 2 to 6. Use 4 unless the user names a rhythm (a year by quarter is 4, six months by month is 6). Each period needs at least 7 days.
- `--days=N` - the whole window. Without it, timeline mode covers 365 days. `--as-of` still sets the end date.

Every period is a full research run, so source requests, including paid ones, multiply by N. When a paid source is active and the user did not ask for a timeline by name, say so in one line before running.

- Timeline mode needs the local engine. It rejects comparisons, `--deep-research`, `--hiring-signals`, `--discover` and `--drill`.
- Write plan queries that hold for the whole window. Leave out names and events that belong to one period.
- Host inputs (`--x-posts`, `--reddit-threads`, `--shortform-urls`) cover the whole window. Spread the searches across it, or the older periods will hold none.

## Read the evidence

`## Timeline` lists the periods, oldest first: dated items per source, gaps, and the numbered clusters that fall in each. The quotes and links are in those clusters.

- Counts show what the search returned under the same budget for each period. They are not a measure of how much people talked, so never report a rise or fall in volume from them.
- A gap or a `Not researched` period is missing coverage, never silence. YouTube and other sources that search newest first return little for older periods.
- Jobs lists only roles still open today, by posting date. Never read it as hiring over time.
- A source present in only some periods cannot support a claim of change on its own. Prefer a source that has items on both sides of the change.

## Write

Use the GENERAL template from the synthesis reference and keep every root law. After `What I learned:`:

1. Lead with the change: what people said early, what they say now, and what happened in between.
2. Then one bold-lead-in paragraph per period, oldest first, naming its dates in the lead. Merge neighbouring periods that say the same thing.
3. Date every quote. Support each turning point with a source from before it and one from after it.
4. If the periods do not differ, say that opinion held steady. If the evidence is too thin to tell, say that and name the thin periods.
