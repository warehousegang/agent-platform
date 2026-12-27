# 28. A client takes documents by email, and mail that isn't trusted waits for a person

**Status:** accepted

## Context
[ADR 0016](0016-ingest.md) lets a client's own mail system post to us with a token. A client added from the site has no
such system, only people who forward email. So the platform has to receive mail itself, and an email address is open to
anyone who learns it. A `From` line proves nothing.

## Decision
* **One address per client:** its ID, a random tag and the mail domain. The client comes only from the address, and the
  tag is compared in constant time. An unknown client, a wrong tag and an address that's off look the same, and the
  sender hears nothing either way. A new tag can be made at any time, which ends the old address.
* **The client's own staff decide**, on a page only people who may add documents can open. The choices are on or off, and
  whose mail goes straight to the agent: the senders they list, or anyone. It starts with the list. Our engineers can't
  see the mail or change this.
* **Mail goes to the agent only if every check passes:** no virus, not spam, a sender confirmed by DMARC, on the list
  unless it's open to anyone, some text to read, not too long, and under 60 an hour. Only a clear pass counts, never
  "unsure".
* **Everything else waits for a person,** with the reasons shown. It's kept in its own table, which no tool reads, so the
  agent can't find it. Somebody lets it in, and the run then acts as them, or discards it. Both happen once, are logged,
  and empty the stored text. Up to 500 can wait per client; past that, mail is dropped with an error in the log.
* **From there it's an ingest like any other:** one document, one run limited to that document, a fixed task, once per
  message. The message's identity is a hash of what the sender wrote, so nobody can take the ID of someone else's mail.
* **Settings are in their own table,** not the client's config. The config is what the eval gate tested, and who may
  write in shouldn't need a new test.

On AWS, SES receives and scans the mail, stores it in S3 for 30 days, and puts a note on a queue. A small function reads
the mail and posts its text to the app. It parses strangers' mail with no way to reach the database. Its request is
signed with a key that only it and the app have, and the signature is checked before the app reads the body. SES's
results come from the note, never from headers in the mail, which a sender can write. Mail the app can't take is retried
for about three hours, then kept aside with an alarm. In Terraform it's one setting, `mail_domain`, empty by default.

## Consequences
* SES, S3 and Lambda are stood in for in the tests. On 2026-12-27 one real email, sent by hand, went through all of them
  on AWS and became a document. No other mail provider or attachment has been tried.
* **Attachments aren't read.** The document names them. An email with only a PDF waits for a person, who can't do much
  with it yet. Reading PDFs is the next gap to close.
* A sender whose domain has no DMARC record can't be confirmed, so their mail always waits, even if they're listed.
* DMARC confirms the domain, not the person. Someone inside a listed company could write as a colleague.
* Forwarding by hand works, because the forwarder is the sender. Automatic forwarding usually fails DMARC, so it waits.
* Nobody is told that mail is waiting. The Documents page shows a count.
* Runs act as whoever last saved the settings. When that person leaves, all mail waits until someone else saves them.
* A client whose ID is over 51 characters can't have an address, because email allows 64 before the @.
