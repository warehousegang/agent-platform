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

## Consequences
* It's one person, twenty documents and one batch. It shows the method, not what a client would
  save, and every page that shows it says so.
* The person has already seen the documents when they review the agent's flags, so review time may be
  low. A second person would fix that.
* The key is in a public repo, so the timed person has to choose not to read it.
* The result doesn't change a client's assumed minutes by itself. That stays a reviewed config change.
* Each document runs in its own throwaway client, so this says nothing about how the agent finds
  documents among many.
