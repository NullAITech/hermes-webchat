"""Tests for Shareable Prompt Links & Dual-Engine Controls (v2.3.0).

Pins the ?prompt= contract between the copy control, the one-shot prefill
applier (never auto-sends), the caps, the delegated click wiring, the real
control IDs, dual-engine switcher elements, plus the 2.3.0 release version pins.
"""
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HTML = (REPO / "index.html").read_text()
JS = (REPO / "app.js").read_text()


def test_share_button_present_and_delegated():
    assert 'data-act="copylink"' in HTML
    assert 'title="Copy shareable link that pre-fills this prompt"' in HTML
    assert 'act === "copylink"' in JS


def test_oneshot_prefill_applier():
    assert "function applyPromptFromURL()" in JS
    assert "function copyPromptLink(" in JS
    assert "__promptLinkConsumed" in JS
    assert "applyPromptFromURL();" in JS


def test_prefill_never_autosends():
    idx = JS.index("function applyPromptFromURL()")
    end = JS.index("function copyPromptLink(")
    body = JS[idx:end]
    assert "fetch(" not in body
    assert "send" not in body.lower().replace("urlsearchparams", "")


def test_prompt_capped():
    assert ".slice(0, 2000)" in JS


def test_serialized_and_switcher_ids_exist():
    for cid in ("input", "chips", "count", "engHermes", "engAgy", "modelSelect", "refreshModelsBtn", "customModelBtn"):
        assert 'id="%s"' % cid in HTML, cid


def test_no_new_innerhtml_sinks():
    assert JS.count("innerHTML") <= 14
    assert HTML.count("innerHTML") == 0


def test_version_pinned():
    assert 'VERSION = "2.3.0"' in (REPO / "server.py").read_text()
    assert 'VERSION = "2.3.0"' in (REPO / "bin" / "hermes-webchat").read_text()
    assert '"softwareVersion": "2.3.0"' in HTML
    assert "Zoth Console` v2.3.0" in (REPO / "README.md").read_text()
    assert "2.1.0" not in HTML
