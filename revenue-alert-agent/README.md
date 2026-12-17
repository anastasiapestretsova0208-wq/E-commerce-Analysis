# Revenue Alert Agent

An agent that watches an online store's weekly revenue, posts to Slack when it drops, and explains the likely cause.

**Stack:** Python, DuckDB, SQL, Slack webhooks, Claude, Windows Task Scheduler, pytest · [Українською](README.uk.md)

## The problem

Revenue drops are easy to miss in a dashboard, and simple alerts are easy to ignore:

- a week looks fine until its refunds arrive two weeks later;
- a holiday peak makes every normal week after it look like a decline;
- a missing export looks exactly like a drop in sales;
- the same decline is reported again and again until people mute the channel.

This project handles each of these cases explicitly, so a message in Slack is worth reading.

## What it does

On every run the agent:

1. loads new CSV exports into DuckDB, without duplicating or overwriting existing rows;
2. checks data quality, and reports a data problem instead of a misleading revenue number;
3. compares the latest full week with the average of the previous 4 full weeks;
4. if revenue is down by 10% or more, finds the products and channels that fell the most;
5. asks Claude to investigate the cause with read-only SQL, and posts everything to Slack.

<!-- Screenshots: add the files to docs/ and remove these comment markers.
![GROSS alert in Slack](docs/slack-gross-alert.png)
![NET alert in Slack](docs/slack-net-alert.png)
-->

## Architecture

```mermaid
flowchart LR
    CSV[CSV exports] --> ingest[Ingest<br/>idempotent, per-file transaction]
    ingest --> quality{Quality checks}
    quality -- OK --> marts[SQL marts<br/>daily and weekly revenue]
    quality -- FAIL / STALE --> slack[Slack]
    marts --> detection[Detection<br/>GROSS and NET vs baseline]
    detection -- drop of 10% or more --> ai[AI explanation<br/>read-only SQL]
    ai --> slack
    ingest -. file problems, conflicts .-> slack
```

| Step | Where | Notes |
|---|---|---|
| Ingest | `src/ingest.py`, `sql/schema.sql` | Files are recognised by SHA-256. A known key with different values is logged as a conflict, never overwritten |
| Quality checks | `sql/quality_checks.sql` | Duplicate keys, negative amounts, orders and items that don't add up, stale data |
| Marts | `sql/marts.sql` | Only the last 21 days and the days touched by new files are recalculated |
| Detection | `sql/marts.sql`, `sql/revenue_checks.sql` | One SQL macro serves both the daily run and the backtest |
| Explanation | `src/explainer.py`, `src/select_only.py` | Claude Code or the Anthropic API |
| Delivery | `src/messages.py`, `src/slack.py` | A message is logged only after Slack accepts it, so failed ones are retried |

All business logic lives in `sql/`. Python only orchestrates.

## Key decisions

### GROSS now, NET later

Refunds in this dataset arrive 2 to 16 days after the order. A week's net revenue therefore isn't final until 16 days after the week ends.
The agent checks each week twice:

- **GROSS** (before refunds), right after the week ends: a fast, preliminary signal;
- **NET** (after refunds), 16 days later: the confirmed result.

Refunds are assigned to the date of the order, not the date of the refund, so both numbers describe the same sales.

In a backtest over three years, the agent raised 33 GROSS alerts in 150 weeks. NET confirmed 31 of them and rejected one;
the last was still waiting for refunds.

### Rolling baseline

Each week is compared with the average of the previous 4 full weeks rather than with the previous week alone.
After Valentine's Day 2015, revenue was down 26.4% against the previous week but 13.7% against the rolling average, because one peak week weighs less in an average of four.

### Example: the Valentine's Day effect

An average of four still isn't immune to a holiday. In the week of Feb 9–15, 2015, sales of The Forever Love Bear reached $21,656, up from $5,000–8,000 in each of the three weeks before.

| Week of Feb 16–22, 2015 | Baseline | Change |
|---|---|---|
| With Valentine's week in the baseline | $33,372 | **-13.7%**, alert |
| Without it | $31,465 | **-8.5%**, below the threshold |

The threshold is a business decision, so the agent doesn't tune it to hide such cases. It sends the alert, and the AI explanation says
how much of the drop comes from the inflated baseline. The same pattern is visible in February 2014.

### Episodes instead of repeated alerts

Consecutive weeks of decline form one episode. The first message is complete; the following weeks get a single line: `Drop continues (week 2)`.

### Missing data is not a drop

If a day has neither orders nor website sessions, its export didn't arrive. That week isn't evaluated, isn't used in any baseline, and is checked again once the data is loaded.
In a simulation with one day removed, this rule prevented two false alerts: GROSS -17.7% and NET -17.9%.

A day with sessions but no orders may be a real outage, so that week is evaluated and the message gets a note.

### A tightly limited AI step

Claude has one tool: a single `SELECT` per call, at most 200 rows, on a read-only copy of the database, with no file or network access from SQL.
The answer is limited to 80 words. If the step fails or takes longer than 3 minutes, the alert goes out without an explanation.

## Example messages

A real alert from the demo run on the historical data:

```text
🔻 GROSS revenue dropped 13.7% — preliminary, refunds may arrive until Mar 10
Week: Feb 16 – Feb 22, 2015

Current: $28,790
Baseline: $33,372 (average of the previous 4 full weeks)
Difference: -$4,582 (-13.7%)

Top product declines:
• The Forever Love Bear: -$6,239 ($3,839 vs $10,078)
• The Birthday Sugar Panda: -$632 ($4,415 vs $5,047)
• The Hudson River Mini bear: -$172 ($3,989 vs $4,161)

Top channel declines:
• gsearch / nonbrand / desktop: -$2,154 ($13,991 vs $16,145)
• (none) / (none) / desktop: -$1,636 ($4,683 vs $6,319)
• bsearch / nonbrand / desktop: -$623 ($2,733 vs $3,357)

💬 Explanation (AI): The drop is partly an artifact: Valentine's Day sales of The Forever Love Bear ($21,656)
inflated the baseline week of Feb 9, 2015. Without that week, GROSS is still down: -8.5%, with orders -6.6% as
conversion slipped from 8.59% to 8.12% on nearly flat sessions. Last year showed the same post-Valentine's fall
(-23.1% week over week, versus -26.4% now). I infer the rest is mostly fading bear demand. No missing days;
no refund spike yet, but refunds are incomplete.
```

Other messages:

```text
🔻 GROSS revenue: Drop continues (week 2) — Feb 23 – Mar 1, 2015: -12.7%, $28,826 vs $33,024 (-$4,198)
Missing data: 15 Jan 2015 — week 12 Jan – 18 Jan not evaluated
File not loaded: website_sessions_2014-11-12.csv — missing columns: user_id
Data conflicts: 1 rows
New columns in orders: coupon — not loaded
```

## Data

The project uses the same data as the [E-commerce Analysis](../README.md), the **Maven Fuzzy Factory** training dataset: a fictional toy store with about 32,000 orders and 473,000 website sessions from March 2012 to March 2015.
The CSV files and databases are not included in this repository.

Download the dataset from the Maven Analytics Data Playground: [Toy Store E-Commerce Database](https://mavenanalytics.io/data-playground/toy-store-e-commerce-database).

## Getting started

You need Windows and Python 3.13. Run the commands in PowerShell, in the `revenue-alert-agent` folder.

1. Install the dependencies and create your local settings:

   ```powershell
   python -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   copy config.example.yaml config.yaml
   copy .env.example .env
   ```

2. Unpack the dataset into `data/source`, so that `data/source/orders.csv` and the other files are there.

3. Replay part of the history without sending anything. The first alert appears on day 23:

   ```powershell
   .\agent run --dry-run --runs 23
   ```

4. To send messages to Slack, create an [incoming webhook](https://api.slack.com/messaging/webhooks), put its address into `.env`, and start the demo:

   ```powershell
   .\agent demo
   ```

   The demo plays one day of history every 5 minutes on its own database, marks messages with `[DEMO]`, and turns itself off after the last day.

AI explanations are optional. They need either [Claude Code](https://code.claude.com/docs) installed and signed in, or `explainer: api` in `config.yaml` and an `ANTHROPIC_API_KEY` in `.env`. Without them, alerts are sent without an explanation.

| Command | Action |
|---|---|
| `.\agent status` | Show the mode and the next scheduled run |
| `.\agent log` | Show the latest log |
| `.\agent stop` | Turn the schedule off |
| `.\agent reset` | Start the demo from the beginning |
| `.\agent production` | Run daily at `production_time`, with today as the reference date |
| `.venv\Scripts\python -m src.backtest` | Compare baselines over the whole history |
| `.venv\Scripts\python -m pytest` | Run the tests |

The tests use temporary folders and a fake Slack, so they need neither the dataset nor any keys.

## Planned

- Record when the net revenue of an already confirmed week changes after a late data load.
- Send an update when a late load changes a reported drop by more than 5 percentage points.

The code comments and the [detailed user guide](README.uk.md) are in Ukrainian.
