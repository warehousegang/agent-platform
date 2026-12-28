# 33. PDF and Word files are read in a process that can reach nothing

**Status:** accepted

## Context
Most business documents arrive as a PDF or Word file. Uploads refused them
([ADR 0022](0022-clients-and-documents-from-the-site.md)), and an email only named them ([ADR 0028](0028-documents-by-email.md)). Reading one means running a large parser on a file
a stranger may have made. The app process has the database password and the signing keys, so it isn't the place for that.

## Decision
* **A separate process for each request's files** (`file_reader.py`), which exits afterwards. It gets the files' bytes
  and nothing else: no secrets in its environment and no database address. Before it opens a file it gives up the
  network, starting programs, and opening any file except the libraries it runs on. It has 15 seconds and 256 MB, and
  at most two run at once.
* **Text only.** `pypdf` reads PDFs, including what was typed into a form's fields. Word files are read with Python's own
  zip and XML modules, and one that declares XML entities is refused. A table row stays on one line, so a label stays
  beside its value. What a file is comes from its content, never from its name.
* **From there it's plain text like any other.** The same limit of 50,000 characters applies, and what the agent saves
  must still appear in that text.
* **Uploads** can be 5 MB. A file that can't be read is refused with the reason, and nothing is stored.
* **By email**, up to 5 files and 5 MB in all are read, also inside a forwarded mail. They're added to the mail's text.
  If any of them can't be read, the whole mail waits for a person, who sees which file and why. Nothing is opened unless
  the virus scan passed. The function on AWS sends the files along unopened.
* **A mail's identity now covers its files**, so the same words with another attachment are another mail.

## Consequences
* **Scans and photos have no text and are refused.** Reading them needs OCR or a model that sees images.
* The original file isn't kept by the app, only its text. An emailed one stays in S3 for 30 days.
* Layout is lost. A PDF with columns can come out in an odd order, and a value the agent can't find is left out.
* The limits inside the process are Python's audit hooks, as in [ADR 0007](0007-sandboxed-tool-workers.md). They stop
  Python code. A file that took over the interpreter through a bug in native code could get past them, and would then run
  as the app's user. A separate container or microVM would stop that.
* Attachments of an uploaded `.eml` file aren't read, and neither are those sent to the token API
  ([ADR 0016](0016-ingest.md)).
* The tests use files made by the tests. No real PDF from a business has been tried yet.
