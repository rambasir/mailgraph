# Mailgraph

A private email knowledge graph with passage-level evidence. Run it from this directory on Linux or macOS with Python 3.10+ and SQLite FTS5. The default build uses the Python standard library, reads local files and makes zero model calls.

## Build and ask

One command builds the managed message store, extracted graph, search index, evidence for the ten questions, metrics and call log.

```sh
python3 -m mailgraph build /path/to/corpus.zip
```

A directory works too. With no argument the command reads `./corpus/`. Supply the entire snapshot for this command. It synchronizes additions, modifications and removals. ZIP members are read in place. Files under a ZIP's `corpus/` directory get the same relative IDs as the equivalent unpacked directory. The reader accepts text email files with a .txt, .eml, .email or .mail extension, plus extensionless files. Check `skipped_paths` in the build metrics for other formats.

```sh
python3 -m mailgraph ask 'Who is following up on the Richardson Products invoice?'
python3 -m mailgraph ask 8
python3 -m mailgraph verify --source /path/to/corpus.zip
```

Free-text questions search graph assertions with SQLite FTS5 and BM25. Questions about senders, recipients or copied people search the corresponding participant edges. The default limit is 12 passages. Use `--limit N` to change it. A numbered question displays its reviewed answer when available, otherwise it returns all matching evidence candidates. A zero-result search means the graph could not establish an answer. Subject and neighbouring assertions help with retrieval. Each displayed statement has its own citation.

## Outputs

| Path | Contents |
| --- | --- |
| `build/graph.json` | Typed nodes and edges. Each edge has at least one exact source citation. Occurrences include the decoded source view so the JSON can be audited on its own. |
| `build/evidence.md` | Ranked source material for all ten questions. Question 8 scans date-bearing assertions for scheduling language. Review these results for historical status, responsibility and coverage. |
| `build/answers.md` | Appears once at least one answer has been reviewed. Each claim prints its document path and ID, message ID and ordinal, occurrence, exact quote and offsets. |
| `build/metrics.json` | Corpus counts, extraction counts, citation checks, elapsed build time, snapshot ID, skipped inputs and model usage. |
| `build/model-calls.jsonl` | One row per attempted provider call in this store's lifetime. Zero calls produce an empty file. Unknown usage is null. |
| `build/state.sqlite` | Managed source occurrences, extraction cache, durable call ledger, erasures and reviews. Keep this store across imports. |
| `build/search.sqlite` | Searchable graph passages, citation blocks and reviewed answers. Interactive queries read this index. |

The supplied example graph and metrics come from **four synthetic test files** in `tests/fixtures/`. The Corvane archive is pending upload. The example creates no Corvane findings.

```sh
python3 -m mailgraph --state /tmp/mailgraph-demo build tests/fixtures
python3 -m mailgraph --state /tmp/mailgraph-demo ask 'Who will submit the revised Station 7 request?' --limit 1
python3 -m mailgraph --state /tmp/mailgraph-demo verify --source tests/fixtures
python3 -m unittest discover -s tests -v
```

The first retrieved answer for that example is “Jordan Moss will submit the revised request by March 6.” The adjacent From header identifies the author, Dana Pike. In the graph, the actor edge leads to Jordan and the copied-to edge leads to Eve Linn.

## Evidence and identity

The graph connects a document to each message occurrence, an occurrence to a message, a message to its assertions, and assertions to their named arguments. Headers have separate sent-by, addressed-to, copied-to and blind-copied-to relationships. A payment node identifies a reference to payment. The assertion and its wording establish whether money moved.

IDs have a type prefix and 96 bits of SHA-256 over canonical JSON keys. A document ID uses its source-relative path. An occurrence uses its document, body hash, headers and a duplicate counter. A message uses the RFC Message-ID when available, otherwise its body, sender and date. Missing sender/date metadata yields an occurrence-specific message. Body hashes are independent of sender, date and path. An email address identifies a person. Name-only aliases require a unique observed match. Unresolved names stay scoped to their message. Amounts and incomplete dates also keep message scope.

Evidence offsets are half-open Unicode character positions in the indicated occurrence's body or indexed raw header. A citation to a wrapped forward retains the original quote marks and newlines. For MIME mail, check the decoded plain-text or HTML visible-text view recorded on the occurrence. `verify --source` also reopens the supplied archive, compares document hashes and parsed occurrences, and reproduces the graph from the managed extraction cache.

## Reviewing an answer

Read the graph passages from `ask` or `evidence.md`. Record a separate sentence and supporting citation IDs for each substantive claim, including claims about absence explicitly stated by an author. The following is the input shape. Replace the placeholders with the current snapshot and citation IDs printed by the program.

```json
{
  "snapshot": "snapshot_...",
  "answers": [{
    "number": 8,
    "coverage": "partial",
    "claims": [{
      "text": "The hearing was scheduled for March 12.",
      "citations": ["cite_..."]
    }]
  }]
}
```

```sh
python3 -m mailgraph review /path/to/review.json
```

Accepted coverage values are `answered`, `partial` and `insufficient`. The last may have an empty claim list. The command checks every citation and pins the review to a snapshot. A reviewer still judges whether the quote entails the claim. A change in the corpus invalidates the reviews, including conclusions about absence. An identical rebuild preserves them.

## Updates and erasure

```sh
python3 -m mailgraph build /path/to/ten-new-emails.zip --merge
python3 -m mailgraph erase msg_ID_FROM_GRAPH
```

Merge adds new relative paths and replaces matching paths. It preserves the other documents. For a modified full snapshot, use the standard build command. Both modes hash incoming files, parse changed files, reuse extracted bodies, and rebuild the graph projection, evidence report and search index.

Erasing a **document ID** removes that source and tombstones its path. Facts survive if other documents still support them. Erasing a **message or occurrence ID** suppresses its canonical body everywhere, removes all corresponding managed occurrences and prunes unsupported extractions. This deliberately also erases independent messages with identical bodies. The operation rebuilds derived outputs, clears reviews and compacts SQLite. Tombstones prevent replay from the old ZIP. The hash-only model receipts retain counts. Original ZIPs, separately saved review files, backups and previous downloads are outside the managed store and require separate erasure.

## Optional model extraction

```sh
python3 -m mailgraph build /path/to/corpus.zip --engine openai
```

This mode requires `OPENAI_API_KEY` and sends one whitespace-normalized body per request to OpenAI. Choose it only for an archive approved for that provider. A system instruction requests verbatim propositions and arguments. The validator requires each passage to occur in the body and each argument to occur in its passage. The model defaults to gpt-4o-mini and can be selected with `--model`. The fixture results and benchmark use the local engine.

The ledger reserves a body before sending. Timeouts, invalid output and interrupted sends retain their reservation. Unavailable model results fall back to local extraction. The metrics distinguish provider-reported usage from attempts with unavailable counts. A fresh state directory has a fresh ledger, so retain the original store for subsequent runs. Questions make zero provider calls.

For a new question outside the extraction schema, inspect the source-linked occurrences, add a deterministic extractor and increment `RULES_VERSION`, then rebuild against the same ledger. A human can review a cited passage. A missing attachment or unresolved date remains an evidence limitation.

The design, measurements and scaling limits are in [WRITEUP.pdf](WRITEUP.pdf). Codex implemented the pipeline, created the synthetic fixtures and ran the checks. Hosted extraction was exercised with a mock provider only.
