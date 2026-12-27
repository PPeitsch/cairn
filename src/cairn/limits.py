"""Limits for an agent that connects from outside (`cairn mcp --http --limited`).

A connector reads whatever its user points it at (mail, web pages), so it may end up following
somebody else's instructions with a valid session. The log keeps every version, so nothing it
does is final; these limits keep the damage small and visible:

- the docs of the hidden repos or names (`--hide-repo`, `--hide-name`) do not exist for it
  (`store.Hidden`, applied where `docs` and `history` read);
- an edit cannot empty a doc, nor leave it under half of what another node last wrote;
- deleting and renaming are left as a request (`request:` in the front-matter) that the user
  settles on their own machine.

`undo` takes back, in one go, what a node wrote since a given time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from cairn import clock, docs, edit, history, vocab
from cairn.docs import REQUEST, Doc, Result
from cairn.projection import DocState
from cairn.store import CairnError, Hidden, Store

ACCESS = ("the docs of this cairn that are not hidden from it: reading and writing, but not deleting "
          "or renaming")
MIN_GUARDED = 500      # under this many characters, only emptying the doc is refused


@dataclass(frozen=True)
class Limits:
    hidden: Hidden = field(default_factory=Hidden)


def check_fields(store: Store, doc: Doc, set_: dict | None, unset: list[str] | None) -> None:
    """Refuses an edit of the front-matter that would hide the doc from this connection: it
    would be another way to delete it."""
    meta = {k: v for k, v in doc.meta.items() if k not in vocab.fields(unset or [])}
    meta.update(vocab.meta(set_ or {}))
    if store.hidden.matches(doc.name, meta):
        raise CairnError(f"{doc.name}: this connection has no access to that repo")


def check_body(store: Store, doc: Doc, body: str) -> None:
    """Refuses an edit that wipes the doc. The size is compared with the last version another
    node wrote, so many small cuts add up; a doc only this node wrote is compared with itself."""
    if not body.strip():
        raise CairnError(f"This connection cannot empty a doc ({doc.name}). To delete it, leave a "
                         "request with cairn_request.")
    others = [r.doc.body for r in history.revisions(store, doc) if r.node != store.config.node]
    before = len((others[-1] if others else doc.body).strip())
    if before >= MIN_GUARDED and len(body.strip()) * 2 < before:
        raise CairnError(f"This connection cannot cut a doc to less than half ({doc.name}: from "
                         f"{before} to {len(body.strip())} characters). Do it from a node, or keep "
                         "the text and add to it.")


def request(store: Store, ref: str, action: str, detail: str) -> Result:
    """Leaves a request to delete or rename a doc in its `request:` field."""
    detail = " ".join(detail.split())
    if not detail:
        raise CairnError("A request needs a detail: the reason to delete it, or the new name.")
    doc = docs.find(store, ref)
    text = f"rename to {docs.normalize_ref(detail)}" if action == "rename" else f"delete: {detail}"
    return edit.apply(store, doc.id, set_={REQUEST: text}, expected_head=doc.head)


# ──────────────────────────────────────────────────────────────── undo

@dataclass
class Undo:
    reverted: list[tuple[str, int]] = field(default_factory=list)    # (doc, how many changes)
    created: list[str] = field(default_factory=list)                 # the node created them: deleted
    skipped: list[tuple[str, str]] = field(default_factory=list)     # (doc, why)


def parse_since(text: str) -> str:
    """A local date or date and time, as an event timestamp."""
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise CairnError(f"--since expects a date (2026-03-10) or a date and time "
                         f"(2026-03-10T14:30): {text!r}") from None
    return when.astimezone(UTC).isoformat(timespec="microseconds")


def undo(store: Store, node: str, since: str, apply: bool = False) -> Undo:
    """Takes every doc back to how it was before the first change `node` made since `since`. A
    doc somebody else changed after that is left alone: undoing it would lose their work. Without
    `apply` it only says what it would do."""
    out = Undo()
    with store.writer() as w:
        for doc in docs.all_docs(store):
            revs = history.revisions(store, doc)
            first = next((i for i, r in enumerate(revs) if r.node == node and r.ts >= since), None)
            if first is None:
                continue
            if doc.divergent:
                out.skipped.append((doc.name, "it has divergent branches: `cairn resolve` first"))
                continue
            other = next((r for r in revs[first:] if r.node != node), None)
            if other is not None:
                out.skipped.append((doc.name, f"{other.node} changed it afterwards: see `cairn log`"))
                continue
            if first == 0:
                out.created.append(doc.name)
                if apply:
                    w.emit("delete", doc.id, {"set": {"deleted": clock.today(),
                                                      "deleted_reason": f"undo of {node}"}})
                continue
            old = revs[first - 1].doc
            change = history.change(doc, DocState(name=old.name, meta=old.meta, body=old.body,
                                                  links=old.links))
            if not change:
                continue
            if "name" in change and docs.name_taken(store, old.name):
                out.skipped.append((doc.name, f"its old name ({old.name}) is taken"))
                continue
            out.reverted.append((doc.name, len(revs) - first))
            if apply:
                w.emit("edit", doc.id, change)
        for doc in docs.deleted_docs(store):
            last = store.projection.db.execute("SELECT node, ts FROM events WHERE id = ?",
                                               (doc.head,)).fetchone()
            if last and last["node"] == node and last["ts"] >= since:
                out.skipped.append((doc.name, "it is deleted: `cairn restore` brings it back"))
    return out
