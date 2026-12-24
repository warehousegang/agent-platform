# 13. The baseline is measured on invented documents, by timing a person

**Status:** accepted

## Context
Hours saved rest on "minutes per document by hand", which for our fictional clients is invented
(ADR 0012). The documents have to stay invented. The time it takes a person to process them doesn't.

## Decision
* **Same work for both.** Twenty invented, messy dealer applications for one fictional client, with an
  answer key. A person does them on a timed page, and the agent does them on a live model. Both get the
  same written rules, and one function grades both.
* **The agent's side includes the person.** Whatever the platform flags is timed as a person reviews
  it. The agent's figure is that person's time and the errors left afterwards.
* **Honest timing.** The clock runs only while a document is on screen. Pauses and gaps over ten
  seconds don't count. Three practice documents come first and are left out.
* **The key stays out of the way.** The timed page and the agent run never load it. No score is shown
  until every part is done, so the by-hand score can't influence the review.
* **Results are files in the repo**, with raw answers and times, the model, the date and a hash of the
  documents and rules. They are never overwritten, and scores are worked out when shown. Only
  results with the current hash are compared, and the newest one counts, not the best.
* **The page runs on the person's own machine.** The public demo only shows the comparison.

## First result, 2026-12-23
By hand: 0.25 minutes a document, 11 of 20 wrong. Five of those saved a contact where the rules say to
save nothing, and six had the wrong contact details. The agent on claude-haiku-5-5: none wrong, none flagged,
$0.0008 a document. The misses were checked against the documents and the key wasn't changed.

This is a result about careful reading at speed on one small batch. It isn't a claim about hours saved: 0.25
minutes is far below the 12 that Northwind's config assumes, and that 12 is invented.

*Later change:* the 12 is now 2. That is closer to what was timed, but it's still a guess, meant to leave room for
finding the document and opening the CRM, which the test didn't time. It stays labeled as assumed.

## Consequences
* It's one person, twenty documents and one batch. It shows the method, not what a client would
  save, and every page that shows it says so.
* The person has already seen the documents when they review the agent's flags, so review time may be
  low. A second person would fix that.
* The documents, the rules and the key were written by the same AI, and the agent runs on a model from the
  same company. They may suit it better than real paperwork would.
* If nothing is flagged, no review time is measured. The page says so rather than letting zero stand alone.
* The key is in a public repo, so the timed person has to choose not to read it.
* The result doesn't change a client's assumed minutes by itself. That stays a reviewed config change. The
  page shows both numbers side by side and says they aren't the same thing.
* Each document runs in its own throwaway client, so this says nothing about how the agent finds
  documents among many.
