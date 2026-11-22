# SPDX-License-Identifier: AGPL-3.0-only
import json
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest

from app import render, summarize
from app.transcript import build_turns

from helpers import SCRIBE, SUMMARY


class FakeClient:
    def __init__(self, text, stop_reason="end_turn"):
        self.calls = []
        msg = SimpleNamespace(stop_reason=stop_reason, stop_details=None,
                              content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)])

        @contextmanager
        def stream(**kw):
            self.calls.append(kw)
            yield SimpleNamespace(get_final_message=lambda: msg)

        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream))


def test_summarize_requests_structured_output_with_fallback():
    fc = FakeClient(json.dumps(SUMMARY))
    out = summarize.summarize("[00:00:00] Speaker 1: hi", meeting_start="2026-10-05 15:29", duration="8:51",
                              client=fc)
    assert out == SUMMARY
    kw = fc.calls[0]
    assert kw["model"] == "claude-opus-5-5"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert kw["output_config"]["format"]["schema"]["required"] == list(summarize.SUMMARY_SCHEMA["required"])
    assert kw["output_config"]["effort"] == "high"
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert "<transcript>\n[00:00:00] Speaker 1: hi\n</transcript>" in kw["messages"][0]["content"]


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_summarize_raises_on_bad_stop(stop):
    with pytest.raises(summarize.SummaryError):
        summarize.summarize("x", meeting_start="", duration="", client=FakeClient("{}", stop))


def meeting():
    return render.Meeting(start=datetime(2026, 10, 5, 15, 29), duration_s=531.9, source_file="Voice_261005_152926.m4a",
                          audio_name="a.m4a", pdf_name="a.pdf", summary=SUMMARY, turns=build_turns(SCRIBE), language="rus")


def test_pdf_html_escapes_content():
    h = render.pdf_html(meeting())
    assert "Бюджет &lt;важен&gt;" in h and "<важен>" not in h
    assert "Speaker 2 (Саша?):" in h


def test_caption_fits_telegram_limit():
    m = meeting()
    m.summary = {**SUMMARY, "description": "x" * 5000}
    assert len(render.telegram_caption(m)) <= 1024


def test_real_pdf_renders_cyrillic():
    pytest.importorskip("weasyprint")
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        dest = Path(d) / "m.pdf"
        render.write_pdf(meeting(), dest)
        data = dest.read_bytes()
    assert data.startswith(b"%PDF") and len(data) > 3000
