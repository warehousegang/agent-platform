# 21. The pages read like a firm's reporting tool, and the demo gets a labeled sample history

**Status:** accepted

## Context
The pages were built for engineers: a monospaced typeface, raw event names and a table per query. The people
they're for are an owner comparing companies, a manager checking what an agent did and a reviewer deciding a
flagged run. The demo also held four runs, so no page showed what it was for.

## Decision
**The pages**
* **They answer the reader's question first.** The portfolio shows totals, then companies side by side, then
  documents per week. The review page puts the source document beside what the agent proposed. A run's page tells
  its steps in sentences.
* **The log stays one click away, unchanged.** The sentences are made from it (`wording.py`) when the page is drawn.
* **The rule for who sees a run's content covers the new parts too.** The document a run read and the contact it
  saved go through `hide_run_content`, like its stop reason. Without the run's roles they're blank.
* **A total takes the label of its weakest part**, so one estimate makes the total an estimate.
* **Still server-drawn HTML.** No framework, no script and nothing loaded from another host. The typeface is Libre
  Franklin (open license), served from this repo.

**The sample history**
* **Eight weeks, 709 runs, two of the fictional clients.** The demo adds it at startup. Nothing else calls it.
* **Only the documents and the times are invented.** Each run goes through the real loop, policy engine, tools,
  validators and context graph, and replays like any other. The model is the offline one, or a script when a run
  has to go wrong. Decisions by reviewers are invented too, and so are their notes and minutes.
* **Every such run is marked `sample`.** Its page says so, and no figure that includes one is called measured or
  entered. Those read "Simulated" and give the count.
* **It loads once.** Each client's history is one transaction behind a lock, so a second start adds nothing.

## Consequences
* The audit log in the demo holds rows with times in the past. The log is still append-only and the rows can't be
  changed. A real client never gets them.
* Sample runs don't use a tool worker process each: 709 would take minutes. They run in the app's own process with
  the same tools and checks. So they show nothing about the sandbox (ADR 0007), and their durations are invented.
* They don't move a client's start date or its time to first value.
* The history ends when it was first loaded. On a database that lives for months it grows old, and nothing renews it.
* The portfolio's hours are built on minutes per document that were invented for these clients (ADR 0012), so more
  runs make the number bigger, not better supported.
* The labels on the pages changed: "assumed" now reads "Estimate", "approved" reads "Accepted". The stored values
  and the API didn't.
