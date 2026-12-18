# Decommissioning DAISY

[LESSONS_LEARNED.md](LESSONS_LEARNED.md) covers what I learned building it.
This covers what I learned turning it off, which turned out to be the more
interesting half.

[BUSINESS_CASE.md](../BUSINESS_CASE.md) explains why it was retired. Short version:
the org adopted a vendor assistant and native Workspace AI, which was always the
exit condition. Nothing here is about that decision. This is about the mechanics,
and about three things I got wrong.

---

## 1. Verify the backup before you believe it

Before running any deletion step I went to check the archive. Three sources of
truth, three different answers.

| Source | Said |
| --- | --- |
| Project tracker | Backup step complete |
| Runbook page | Firestore export pending |
| The storage bucket | No export. Anywhere. |

The archive held the git bundles and the container images, all present and correct.
The Firestore prefix did not exist. A manifest file sitting inside the archive said
so in its own words: `Firestore export: pending`.

Two irreversible deletion steps were queued behind that backup, and the tracker said
it was safe to proceed.

## 2. The manual steps and the automated step ran as different identities

The archive had been assembled by hand. A person ran those commands, so the uploads
executed as a **user account** that held write access on the bucket. They worked.

A Firestore managed export does not run as you. It runs as the project's
**Firestore service agent**, a separate principal. That identity had never been
granted any access to the archive bucket.

So every manual step in the runbook succeeded and the single automated step failed,
as an async operation nobody went back to read.

**The lesson:** when a runbook mixes commands you type with jobs a cloud service
runs on your behalf, there are two principals involved. The access you can confirm
for yourself tells you nothing about the second one. Grant it and verify it
separately.

## 3. The documented fix was incomplete

The runbook had anticipated this and said to grant the service agent
`roles/storage.objectAdmin`. I granted it. The export failed again with the same
`PERMISSION_DENIED`.

objectAdmin covers objects. A Firestore export also calls `storage.buckets.get`,
which lives in `roles/storage.legacyBucketReader`.

I found it by reading the bucket's existing IAM policy and noticing that Google's
own storage transfer service agent, which demonstrably works against that bucket,
held both roles. Mirroring the pair made the export start on the next attempt.

Anyone following the written runbook would have hit the same wall. It had been
written and never executed. A runbook nobody has run is a draft.

---

## 4. The backup was not what anyone thought it was

This is the part I did not expect.

The export completed: 270 documents, about 87 KB. I had been describing those 270
documents as user content, and the whole reason the deletion steps were blocked was
that deleting the projects would destroy three months of people's work.

Then I looked at what was actually in it.

| Collection | Roughly | What it holds |
| --- | --- | --- |
| `userTokens` | 127 | Per user daily limit, total usage, last reset date |
| `userRoles` | 113 | Role, assigned by, assigned at, active flag, email address |
| `processingTemplates` | 30 | Saved document-processing templates |

That is the whole export. Average document size is 323 bytes and the longest
free-text run in the entire file is 334 characters. There is no conversation
history in it, because there is no conversation history to have: the tools are
stateless request and response forms, and what Firestore was actually holding was
administration.

Two conclusions, both uncomfortable.

**The thing we were protecting did not exist.** The deletion steps were blocked for
three weeks to protect user content that Firestore never stored. The real content
risk was zero. Had I not looked inside the export I would have kept citing it as a
save.

**What we did archive was a staff directory.** `userRoles` carries an email address
for every user, across four company domains. Earlier in the same decommission I had
removed a requirement to export the authentication user list, on the grounds that
copying colleagues' email addresses into a long lived archive creates a retention
obligation for no restore benefit. That reasoning was right. It just did not survive
contact with a second copy of the same data arriving through a different door.

So the export had near zero restore value and a real compliance cost.

That got fixed the same day. The unfiltered export was deleted and replaced with one
limited to the three configuration collections: 32 documents in place of 270, with
everything of restore value still present. The user count is written down; the users
are not.

One detail from that pass is worth keeping. I had worked out the collection names by
scanning strings in the export file. When I asked the API for the real list, two
collections came back that I had missed entirely. Had I built the replacement export
by naming the collections to keep, both would have been dropped silently. Naming the
two to exclude meant being wrong about the rest cost nothing. Prefer deny lists when
the cost of an unknown is losing it.

**The lesson:** "is the backup taken" and "is the backup worth taking" are different
questions, and I answered them three weeks apart. Open the export. A backup you have
never looked inside is a checkbox.

---

## 5. Sequencing the teardown

Having found one wrong assumption I stopped trusting the rest of the plan and
re-derived the order from what is actually reversible.

| Action | Reversible | Window |
| --- | --- | --- |
| Remove a DNS record | yes | immediate |
| Scale a service to zero | yes | immediate |
| Archive a repository | yes | immediate |
| Delete a service | no, rebuild from archived config and image | none |
| Delete a repository | yes, then no | provider's delayed deletion window |
| Delete a cloud project | yes | 30 days |
| Release a static IP | no | none |
| Close the billing account the data lives under | no | hard stop |

Two rules came out of that table.

**Nothing irreversible runs until the backup is proven**, by importing it somewhere
and reading a record back. Not "taken". Proven. An untested backup is a belief.

**DNS comes down before the static IP is released.** Release the IP while a record
still points at it and the name is available for someone else to claim, which is a
textbook subdomain takeover on a host external scanners already watch. Order: DNS
records, domain mappings, services, load balancer and certificates, then the IP.

Then a soak window. Scale the services to zero rather than delete them, archive the
repositories rather than delete them, wait two weeks. Postponing a deletion is cheap
and undoing one is not.

---

## What I would do differently

**Make the backup step prove itself.** "Export taken" is an unfalsifiable acceptance
criterion. "N documents imported into a scratch project and one record read back" is
not. Write it so that being wrong is visible.

**Open the export before you cite it.** Everything in section 4 came from thirty
seconds of looking inside a file I had already called a success.

**Never let a ticket be the source of truth about infrastructure.** Three documents
disagreed and the bucket was right. Check the system, not the description of it.

**Write runbooks against the identity that executes each step**, not against the
person writing them.

**Date the status, not just the state.** The manifest said "pending" and was true on
the day it was written. It still said it six weeks later, by which point it was the
only honest document in the set, for the wrong reason.


---

## 6. The restore test, which caught two more things

An untested backup is a belief, so I imported the replacement export into a scratch
database and read it back. It passed: 25 + 4 + 3 = 32 documents, all readable, field
structure intact. It also found two problems.

**I was wrong about the user ids.** I had written that the replacement export contained
no email addresses and no user ids, and put that claim into four separate documents. The
first half holds. The second half does not: every one of the 25 template documents carries
a 28-character user id, five distinct users, and one role record carries another.

My original check scanned the raw export file for id-shaped strings and found none,
because in the export's binary encoding the ids sit flush against neighbouring bytes and
my pattern required clean word boundaries. The scan was a proxy for the question. Reading
the restored data was the question. What is left is five pseudonymous ids that cannot be
resolved to a person from the archive alone, since the collection mapping ids to emails is
the one I excluded. Lower exposure than 113 email addresses, and not zero, so the record
now says exactly that rather than rounding it to zero.

**The obvious restore destination would have failed.** The export comes from a Firestore
database in native mode. Both candidate destination projects run their default database in
Datastore mode, and the two do not interoperate. Someone restoring during a real incident,
into the default database, would have hit a wall at the worst possible moment. Avoiding it
takes one flag, now written into the runbook.

Neither of those was findable by re-reading documentation. Both took ten minutes of
actually doing the restore.

**The lesson, which is the same lesson as the rest of this document:** a proxy for a
question is not the question. The ticket was a proxy for the bucket. The string scan was a
proxy for the data. The runbook was a proxy for a restore. Each one was confidently wrong,
and each was corrected by going and looking at the real thing.
---

## 7. The second teardown, and why I wrote a tool for it

The same cloud project held a second, unrelated application that also needed to go.
I expected it to be quick, because by then I had a sequence that worked. It was
quick. It was also where I learned that the sequence was the easy part and the
inventory was the hard part.

Three resources carried that application's name in the project. Not one of them
belonged to it alone.

| Resource, named for the app being deleted | What it actually ran |
| --- | --- |
| A service account | Two services of the app I had already decommissioned, plus a third team's backend |
| A container image repository | Another team's prototype, built four months earlier and still serving |
| A proxy with `iap` in its name | No IAP. It was never enabled |

Any of the three would have been a reasonable thing to delete on a name match.
The first would have taken down two other applications. The second would have
broken a colleague's live service with no warning and no obvious cause, since the
failure would have surfaced as an image pull error days later on the next cold
start. The third was not dangerous to delete, but it had been quietly telling
everyone for a year that a public endpoint was protected when it was not.

A naming convention is a claim about ownership. It is not evidence of it.

### Readiness is not usage

Every service in the project reported healthy, every one at 100% traffic. That
tells you a deployment succeeded. It says nothing about whether anyone has called
it since.

Request logs do. Five of the six services in this stack had served **zero requests
in the entire retention window**. Not low traffic. None, for over a year. That
turns a conversation about notice periods and migration plans into a one-line
answer, and it is the single cheapest check available before any decommission.

### The loud service nobody was using

One service in the stack was serving constantly, which looked like the thing that
would block the whole teardown.

Sampling the requests: most of them came from a single address, most responses
were 404s, and the paths being requested were `/.aws/config`, `/phpinfo` and a
framework debug profiler. One client announced itself with a misspelling of
"Mozilla" common to scanning kits.

Nobody was using it. The internet was going through it looking for credentials.
An unmaintained public deployment does not go quiet, it just stops being used by
the people it was built for, and that distinction does not show up in a request
count. It shows up when you look at what the requests are asking for.

### The tool

Those checks are mechanical, so [`tools/decommission_audit.py`](../tools/decommission_audit.py)
does them. Point it at a project and it reports, read-only:

- **Shared dependencies first**, before anything else: every service account and
  image repository used by more than one service, and exactly which services break
  if you delete it. This is the section that exists because of the table above
- Real request counts per service over the full log retention window
- A verdict on whether traffic is genuine use or background scanning, with the
  signals that produced it
- Every public hostname, its backend, and whether IAP is actually enabled rather
  than merely implied by a name
- A teardown order per load balancer chain, DNS first and the static IP released
  last

It issues no deletes, no updates, and enables no APIs. It exits non-zero when it
finds a blocking shared dependency, so it can gate a pipeline.

Run against the project this write-up describes, it reproduced by itself every
finding I had spent a day arriving at by hand, including all three mislabelled
proxies.

### What I would do differently, second time

**Audit before you scope, not after.** I wrote the delete list from the names and
then checked it. Both landmines were found during that check, which worked, but
only because I did not trust my own list. Generating the list from the dependency
graph instead removes the step where being careless is survivable.

**Ask what the traffic is, not how much.** The volume question has a misleading
answer in both directions: a dormant service with scanners looks busy, and a
genuinely used internal tool can look dead at ten requests a week.

**Delete the resource, not the name.** Every mistake available here was a name
match standing in for a dependency check.
