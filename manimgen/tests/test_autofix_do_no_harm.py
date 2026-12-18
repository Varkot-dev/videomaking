"""Auto-fixes may only remove findings, never add one; a repeat error gets one raw retry.

Replays the two fallback storms in the saved run history (diagnosis, Dec 2026):
7 of 8 title-card fallbacks came from the pipeline's own rewrites, not the LLM.

- May 25: a codeguard rule rewrote ``fill_color=`` to ``color=``, so every shape
  with both kwargs got ``color=`` twice (SyntaxError) on every attempt.
- Nov 16: the timing auto-fix inserted ``self.wait(...)  # CUE_FILL`` at column 0,
  outside the class; the safety gate rejected the file on every attempt.

Leaf seams only: the render, the LLM and the logs dir are faked; codeguard, the
safety gate and the guard itself are real.
"""

from __future__ import annotations

import pytest

from manimgen import paths
from manimgen.validator import codeguard, fallback
from manimgen.validator import retry as retry_mod
from manimgen.validator.scene_ast_gate import inspect_scene_code

SCENE = (
    "from manimlib import *\n\n\n"
    "class S(Scene):\n"
    "    def construct(self):\n"
    "        sq = Square(color=BLUE, fill_color=RED, fill_opacity=0.5)\n"
    "        self.play(ShowCreation(sq), run_time=1.0)\n"
    "        self.wait(1.0)\n"
)


def _fill_color_rule(code: str) -> tuple[str, list[str]]:
    """The harmful May 25 rule (commit 452cec7): fill_color= -> color=."""
    return code.replace("fill_color=", "color="), ["fill_color -> color"]


# --- (1) do no harm --------------------------------------------------------


def test_guard_reports_only_findings_the_fix_added():
    broken, _ = _fill_color_rule(SCENE)
    assert codeguard.fix_does_harm(SCENE, SCENE) == []
    harm = codeguard.fix_does_harm(SCENE, broken)
    assert harm and any("SyntaxError" in h for h in harm)
    # A fix that removes a finding is not harm.
    assert codeguard.fix_does_harm(broken, SCENE) == []


def test_harmful_codeguard_rule_is_discarded(monkeypatch, tmp_path):
    monkeypatch.setattr(codeguard, "apply_known_fixes", _fill_color_rule)
    assert codeguard.precheck_and_autofix(SCENE) == SCENE

    scene = tmp_path / "s.py"
    scene.write_text(SCENE, encoding="utf-8")
    result = codeguard.precheck_and_autofix_file(str(scene))
    assert result["ok"] is True, result["stderr"]
    assert scene.read_text(encoding="utf-8") == SCENE


def test_helpful_codeguard_rule_is_kept():
    code = SCENE.replace("ShowCreation(sq)", "Create(sq)")
    fixed = codeguard.precheck_and_autofix(code)
    assert "ShowCreation(sq)" in fixed and "Create(sq)" not in fixed


def test_timing_fix_that_breaks_the_gate_is_discarded(monkeypatch, tmp_path):
    column_zero = SCENE + "self.wait(6.60)  # CUE_FILL auto-inserted\n"
    assert not inspect_scene_code(column_zero).ok
    monkeypatch.setattr(
        retry_mod, "verify_timing", lambda code, cues: {"ok": False, "warnings": []}
    )
    monkeypatch.setattr(
        retry_mod,
        "auto_fix_timing",
        lambda code, cues: (column_zero, ["CUE 0: inserted self.wait(6.60)"]),
    )
    scene = tmp_path / "s.py"
    scene.write_text(SCENE, encoding="utf-8")
    code, _ = retry_mod.apply_timing_gate(SCENE, str(scene), [8.6])
    assert code == SCENE
    assert scene.read_text(encoding="utf-8") == SCENE


def test_local_error_fix_that_adds_a_gate_finding_is_discarded(monkeypatch, tmp_path):
    """Compiles fine but the gate rejects it: the old compile-only check let it through."""
    gate_breaking = SCENE + "self.wait(1)\n"
    assert not inspect_scene_code(gate_breaking).ok
    _loop_seams(monkeypatch, tmp_path, max_retries=2)
    monkeypatch.setattr(
        retry_mod, "apply_error_aware_fixes", lambda code, err: (gate_breaking, ["r"])
    )
    monkeypatch.setattr(
        retry_mod, "_run_and_capture", lambda *a, **k: _crash("TypeError: boom")
    )
    monkeypatch.setattr(retry_mod, "chat", lambda **k: SCENE)
    scene = tmp_path / "s.py"
    scene.write_text(SCENE, encoding="utf-8")
    retry_mod.retry_scene({"id": "section_01"}, SCENE, "S", str(scene))
    assert not scene.read_text(encoding="utf-8").endswith("\nself.wait(1)\n")


# --- (2) one retry with no auto-fixes ----------------------------------------

LLM_CODE = SCENE.replace("run_time=1.0", "run_time=1.5")
_MARK = "# rewritten by a broken auto-fixer\n"


def _crash(stderr: str) -> dict:
    return {"success": False, "video_path": None, "stderr": stderr, "rendered": True}


def _loop_seams(monkeypatch, tmp_path, max_retries: int) -> None:
    monkeypatch.setattr(retry_mod, "MAX_RETRIES", max_retries)
    monkeypatch.setattr(retry_mod, "MAX_ERROR_LLM_FIX_CALLS", 3)
    monkeypatch.setattr(retry_mod, "MAX_VISUAL_LLM_FIX_CALLS", 3)
    retry_mod.reset_run_budget()
    monkeypatch.setattr(retry_mod, "_load_retry_system_prompt", lambda: "sys")
    monkeypatch.setattr(paths, "logs_dir", lambda: str(tmp_path / "logs"))
    monkeypatch.setattr(paths, "preflight_enabled", lambda: False)


@pytest.fixture
def broken_fixer(monkeypatch, tmp_path):
    """An auto-fixer that breaks every file it touches, and a render that fails on it."""
    _loop_seams(monkeypatch, tmp_path, max_retries=2)
    calls = {"chat": 0, "renders": [], "autofix_runs": 0}

    def fake_autofix(path):
        calls["autofix_runs"] += 1
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if _MARK not in text:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text + _MARK)
        return {"ok": True, "stderr": ""}

    def fake_run(scene_path, class_name, dry_run=False, autofix=True):
        with open(scene_path, encoding="utf-8") as f:
            text = f.read()
        calls["renders"].append((autofix, text))
        if _MARK in text:
            return _crash("TypeError: the auto-fixer broke this")
        return {"success": True, "video_path": "/v.mp4", "stderr": "", "overlaps": ()}

    def fake_chat(**kwargs):
        calls["chat"] += 1
        return LLM_CODE

    monkeypatch.setattr(retry_mod, "precheck_and_autofix_file", fake_autofix)
    monkeypatch.setattr(retry_mod, "_run_and_capture", fake_run)
    monkeypatch.setattr(retry_mod, "chat", fake_chat)
    monkeypatch.setattr(retry_mod, "apply_error_aware_fixes", lambda c, e: (c, []))
    monkeypatch.setattr(
        "manimgen.validator.frame_checker.check_frames",
        lambda *a, **k: type("R", (), {"ok": True, "issues": []})(),
    )
    monkeypatch.setattr(
        retry_mod,
        "check_layout",
        lambda *a, **k: {"ok": True, "issues": "", "frames": []},
    )
    return calls


def test_repeat_error_after_llm_fix_retries_once_without_autofix(
    broken_fixer, tmp_path, capsys
):
    scene = tmp_path / "s.py"
    first_draft = SCENE + _MARK  # the fixer already ran on the first draft
    scene.write_text(first_draft, encoding="utf-8")

    ok, video = retry_mod.retry_scene(
        {"id": "section_01"}, first_draft, "S", str(scene)
    )

    assert (ok, video) == (True, "/v.mp4")
    assert broken_fixer["chat"] == 1, "the raw retry costs no LLM call"
    # crash, crash after the LLM fix, then the LLM's answer rendered as written
    assert [a for a, _ in broken_fixer["renders"]] == [True, True, False]
    assert broken_fixer["renders"][-1][1].strip() == LLM_CODE.strip()
    assert scene.read_text(encoding="utf-8").strip() == LLM_CODE.strip()
    assert "retrying once with no auto-fixes" in capsys.readouterr().out


def test_raw_retry_happens_only_once(broken_fixer, tmp_path, monkeypatch):
    """If the raw answer fails the same way, the loop stops (fallback follows)."""
    monkeypatch.setattr(
        retry_mod,
        "_run_and_capture",
        lambda p, c, dry_run=False, autofix=True: (
            broken_fixer["renders"].append((autofix, ""))
            or _crash("TypeError: the auto-fixer broke this")
        ),
    )
    scene = tmp_path / "s.py"
    scene.write_text(SCENE + _MARK, encoding="utf-8")
    ok, video = retry_mod.retry_scene(
        {"id": "section_01"}, SCENE + _MARK, "S", str(scene)
    )
    assert (ok, video) == (False, None)
    assert [a for a, _ in broken_fixer["renders"]].count(False) == 1
    assert broken_fixer["chat"] == 1


# --- (3) the fallback card teaches --------------------------------------------

NARRATION = (
    "Picture a point moving around the unit circle. Its height is the sine of "
    "the angle. How fast is that height changing? At the top it barely moves. "
    "On the right edge it climbs fastest. That rate is exactly the cosine curve."
)


def test_fallback_card_shows_narration_as_bullets():
    section = {"id": "section_03", "title": "Sine to cosine", "narration": NARRATION}
    bullets = fallback._narration_bullets(section)
    assert len(bullets) == 4
    assert bullets[0].startswith("\u2022 Picture a point")
    assert "cosine curve" in bullets[-1], "the conclusion is kept"
    code = fallback._fallback_code(
        "S03FallbackScene", "03", "Sine to cosine", bullets, 20
    )
    assert inspect_scene_code(code).ok
    assert "Picture a point" in code and "self.wait(" in code


def test_fallback_card_without_narration_is_still_gate_clean():
    bullets = fallback._narration_bullets({"id": "s", "title": "T"})
    assert bullets == ["Visual overview"]
    assert inspect_scene_code(
        fallback._fallback_code("XScene", "01", "T", bullets, 5)
    ).ok
