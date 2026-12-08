"""Quote ordering through external-event ingestion and the persisted current artifact."""
from __future__ import annotations

import json

import pytest
from amber_harness import core
from amber_harness.engine import Engine
from amber_harness.store import HarnessStore

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("missing", [{}, {"revision": None}, {"revision": ""}, {"revision": "   "}, {"revision": "Rev"}])
async def test_newer_dated_quote_without_revision_replaces_labeled_quote(tmp_path, missing):
    engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers={})
    try:
        job, _ = await engine.create_job(goal_text="quote ordering", client_request_id="quote-order",
                                         goal_spec={"job_type": "generic", "objective": "quote ordering"})
        for key, attrs in (("labeled", {"revision": "B", "meta": {"quote_date": "2026-12-01"}}),
                           ("unlabeled", missing | {"meta": {"quote_date": "2026-12-02"}})):
            await engine.submit_external_event(job_id=job, event_kind="document_uploaded", dedupe_key=key, payload={},
                artifacts=[{"logical_name": "quote:V-A", "content": key, **attrs}])
        current = await engine.store.read(lambda c: core.latest_artifact(c, job, "quote:V-A"))
        assert json.loads(current["meta"])["quote_date"] == "2026-12-02"
        assert engine.store.blobs.get(current["artifact_id"]) == b"unlabeled"
    finally:
        await engine.close()


@pytest.mark.parametrize("first,second,stale", [
    ({"revision": "B"}, {"revision": "A"}, True),
    ({"revision": "A"}, {"revision": "B"}, False),
    ({"revision": "B", "meta": {"quote_date": "2026-12-01"}}, {"revision": "C"}, False),
    ({"revision": "", "meta": {"quote_date": "2026-12-02"}},
     {"revision": "", "meta": {"quote_date": "2026-12-01"}}, True),
    ({"revision": "B", "meta": {"quote_date": "2026-12-02"}},
     {"revision": "", "meta": {"quote_date": "2026-12-01"}}, True),
])
async def test_missing_date_or_label_uses_only_known_ordering(tmp_path, first, second, stale):
    engine = Engine(HarnessStore(tmp_path / "harness.db"), handlers={})
    try:
        job, _ = await engine.create_job(goal_text="quote ordering", client_request_id="quote-order",
                                         goal_spec={"job_type": "generic", "objective": "quote ordering"})
        for key, attrs in (("first", first), ("second", second)):
            await engine.submit_external_event(job_id=job, event_kind="document_uploaded", dedupe_key=key, payload={},
                artifacts=[{"logical_name": "quote:V-A", "content": key, **attrs}])
        current = await engine.store.read(lambda c: core.latest_artifact(c, job, "quote:V-A"))
        assert engine.store.blobs.get(current["artifact_id"]) == (b"first" if stale else b"second")
    finally:
        await engine.close()
