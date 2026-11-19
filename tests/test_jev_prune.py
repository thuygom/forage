"""Jev relevance-prune layer checks. Offline: the Jev client is stubbed."""

from __future__ import annotations

import os
from unittest.mock import patch

from core import jev_client, pipeline
from core.schema import EvidenceRecord


def _record(index: int, title: str) -> EvidenceRecord:
    return EvidenceRecord(
        result_id=f"r{index}",
        source="test",
        source_type="search_engine_result",
        title=title,
        url=f"https://example.com/{index}",
        canonical_url=f"https://example.com/{index}",
        snippet=f"snippet {index}",
    )


class _StubJev:
    def __init__(self, answers=None, error=None, available=True):
        self._answers = answers or {}
        self._error = error
        self.available = available
        self.calls = []

    def ask(self, state, questions):
        self.calls.append((state, questions))
        if self._error is not None:
            raise self._error
        return self._answers


def test_prune_disabled_without_flag() -> None:
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("WEB_SEARCH_JEV_PRUNE", None)
        assert not pipeline._jev_prune_enabled()


def test_prune_drops_low_probability_records() -> None:
    records = [_record(0, "삼성전자 IR"), _record(1, "완전 무관한 페이지")]
    stub = _StubJev(answers={"r0": {"type": "noul", "noul": 0.9},
                           "r1": {"type": "noul", "noul": 0.05}})
    with patch.object(jev_client, "default_client", return_value=stub), \
            patch.dict(os.environ, {"WEB_SEARCH_JEV_THRESHOLD": "0.5"}):
        kept, pruned = pipeline._jev_prune("삼성전자 IR 공시", records)
    assert [r.result_id for r in kept] == ["r0"]
    assert [r.result_id for r in pruned] == ["r1"]
    assert len(stub.calls) == 1, "one Jev call must answer all records"
    assert set(stub.calls[0][1]) == {"r0", "r1"}


def test_prune_fail_open_on_error() -> None:
    records = [_record(0, "a"), _record(1, "b")]
    stub = _StubJev(error=jev_client.JevError("down"))
    with patch.object(jev_client, "default_client", return_value=stub):
        kept, pruned = pipeline._jev_prune("q", records)
    assert kept == records and pruned == []


def test_prune_passthrough_without_key() -> None:
    records = [_record(0, "a")]
    stub = _StubJev(available=False)
    with patch.object(jev_client, "default_client", return_value=stub):
        kept, pruned = pipeline._jev_prune("q", records)
    assert kept == records and pruned == []


def test_prune_missing_answer_keeps_record() -> None:
    records = [_record(0, "a"), _record(1, "b")]
    stub = _StubJev(answers={"r0": {"type": "noul", "noul": 0.9}})
    with patch.object(jev_client, "default_client", return_value=stub):
        kept, pruned = pipeline._jev_prune("q", records)
    assert [r.result_id for r in kept] == ["r0", "r1"], "missing answer must keep the record"
