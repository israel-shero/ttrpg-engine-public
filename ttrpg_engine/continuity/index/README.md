# Continuity packets

Create a `ContinuityIndex` for an authenticated `ViewAccess` with a
`TranscriptArchive` and trusted `IndexEntry` summaries. Build a new snapshot
when the archive or summaries change. The index reads from the archive and
keeps its original records available through `resolve_source`.

The producer classifies the whole entry, including summary text, entity IDs,
event IDs, revision, and campaign date. Supply public event IDs from the player
projection and player-approved dates. Use `Calendar.at` to obtain dates from an
approved campaign tick. Build archive references with `ArchiveRef.from_record`.
The index checks that each cited record exists in the same campaign and is
visible to the requesting role before it selects current entries or history.
Packets serialize summaries and opaque source IDs. Resolving a source returns
the archived record under the same access, with its original record kind
and provenance.

Use the same key and entry kind for successive revisions of a resource, fact,
relationship, commitment, or question. The highest visible revision wins.
A newer inactive entry removes that key from current state and remains
available in history. Checkpoints share one current slot across keys.
Compact packets put the checkpoint first, then resources, questions,
commitments, facts, and relationships. Within each kind, entries sort by
descending revision and then key. `expand` matches all supplied selectors
(entity ID, event ID, and calendar date) across visible history, including
withdrawn entries. History sorts by descending revision, then kind and key.
Use `offset` to skip earlier matching entries on a subsequent request.

Both formats use the requested UTF-8 byte budget and keep records whole. A
budget that cannot hold the header and checkpoint raises `ValueError`.
A packet stops when the next entry would exceed the budget and sets
`truncated`. To reach that entry, request it with tighter selectors or supply
a larger budget. `byte_count` measures the encoded content exactly.
`estimated_tokens` is the byte count divided by four and rounded up as a
rough sizing heuristic. Actual token counts vary with content and tokenizer.
