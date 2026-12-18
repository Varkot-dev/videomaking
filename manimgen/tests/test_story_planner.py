"""Tests for manimgen/planner/story.py (the Story Planner).

Every LLM call is mocked with a fake that answers by role, so the suite costs
nothing. A real PDF is built with PyMuPDF to check that the whole source is
read (no 24k character cap, no 50 page cap).
"""

import json
import os

import pytest

from manimgen.planner import story as st

pymupdf = pytest.importorskip("pymupdf")


# ── fixtures ────────────────────────────────────────────────────────────────


def _make_pdf(path, n_pages=60, chars_per_page=900):
    doc = pymupdf.open()
    for i in range(n_pages):
        page = doc.new_page()
        body = f"Slide {i + 1}. " + ("Carriers diffuse across the junction. " * 40)
        page.insert_textbox(
            pymupdf.Rect(36, 36, 576, 800), body[:chars_per_page], fontsize=8
        )
    doc.save(str(path))
    doc.close()
    return str(path)


def _beat(role, i, narration=None, takeaway="One idea."):
    text = (
        narration
        or f"Here is beat {i}, and it shows one idea. [CUE] Then the picture moves to the next step clearly."
    )
    n = text.count("[CUE]") + 1
    return {
        "id": f"beat_{i:02d}",
        "role": role,
        "title": f"Beat {i}",
        "takeaway": takeaway,
        "visual_metaphor": "A band diagram.",
        "persists": ["band diagram"],
        "pages": [i],
        "narration": text,
        "cues": [
            {"index": k, "visual": "Technique: fade_reveal. A dot appears."}
            for k in range(n)
        ],
        "duration_seconds": 30,
        "source_confidence": "high",
    }


def _good_beats():
    roles = [
        "hook",
        "question",
        "intuition",
        "formalize",
        "intuition",
        "payoff",
        "breathe",
    ]
    roles.append("cliffhanger")
    beats = [_beat(r, i) for i, r in enumerate(roles, start=1)]
    beats[0]["narration"] = (
        "A meter reads zero across the junction. [CUE] Yet a voltage hides inside it. Where is it hiding?"
    )
    beats[0]["cues"] = beats[0]["cues"][:2]
    beats[-1]["narration"] = (
        "The wall is built and it holds. [CUE] But what happens if we push on it from outside?"
    )
    return beats


class FakeLLM:
    """Answers chat() by role and records every call."""

    def __init__(self, beats=None, audits=None, cards_per_slice=2):
        self.calls = []
        self.beats = beats or [_good_beats()]
        self.audits = audits or [{"issues": [], "verdict": "ok"}]
        self.cards_per_slice = cards_per_slice

    def __call__(self, system, user, images=None, json_mode=False, role=None):
        self.calls.append({"role": role, "user": user, "images": images})
        if role == "story_map":
            first = int(user.split("pages ")[1].split(" ")[0])
            cards = [
                {
                    "name": f"Idea {first}-{k}",
                    "kind": "mechanism",
                    "claim": "Something true.",
                    "why": "Because.",
                    "pages": [first + k],
                }
                for k in range(self.cards_per_slice)
            ]
            return json.dumps({"cards": cards})
        if role == "story":
            ids = [
                line.split(" ")[0] for line in user.splitlines() if line.startswith("c")
            ]
            half = max(1, len(ids) // 2)
            return json.dumps(
                {
                    "series_title": "The one-way door",
                    "central_question": "Why is a diode one-way?",
                    "hook": {"setup": "A meter reads zero.", "question": "Why?"},
                    "payoff": "A hill and a tail.",
                    "question_chain": [
                        {"step": 1, "question": "Q1", "answer": "A1", "cards": ids[:1]}
                    ],
                    "episodes": [
                        {
                            "title": "The wall",
                            "question": "What happens at contact?",
                            "payoff": "A wall builds.",
                            "cliffhanger": "How wide?",
                            "chain_steps": [1],
                            "cards": ids[:half] + ["bogus"],
                        },
                        {
                            "title": "The hill",
                            "question": "How wide?",
                            "payoff": "Exponential tail.",
                            "cliffhanger": "",
                            "cards": ids[half:-1] + ids[:1],
                        },
                    ],
                    "appendix": [],
                    "visual_language": {"colors": {"electrons": "BLUE"}},
                }
            )
        if role == "story_beats":
            sheet = self.beats.pop(0) if len(self.beats) > 1 else self.beats[0]
            return json.dumps(
                {
                    "title": "Ep",
                    "beats": sheet,
                    "check_yourself": {"question": "Q?", "answer": "A."},
                }
            )
        if role == "story_audit":
            return json.dumps(
                self.audits.pop(0) if len(self.audits) > 1 else self.audits[0]
            )
        raise AssertionError(f"unexpected role {role}")


@pytest.fixture
def fake(monkeypatch):
    f = FakeLLM()
    monkeypatch.setattr(st, "chat", f)
    return f


# ── reading the whole source ────────────────────────────────────────────────


def test_load_pages_reads_every_page_without_a_cap(tmp_path):
    pdf = _make_pdf(tmp_path / "long.pdf", n_pages=60)
    pages = st.load_pages([pdf])
    assert len(pages) == 60  # the old parser stopped at 50 pages
    assert (
        sum(len(p["text"]) for p in pages) > 24_000
    )  # the old planner stopped at 24k chars
    assert pages[-1]["page"] == 60 and "Slide 60" in pages[-1]["text"]


def test_sparse_pages_get_an_image(tmp_path):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "x")  # mostly a figure
    doc.save(str(tmp_path / "fig.pdf"))
    doc.close()
    pages = st.load_pages([str(tmp_path / "fig.pdf")])
    assert pages[0]["image"]


def test_slices_respect_size_and_never_mix_sources():
    pages = [
        {"source": "a.pdf", "page": i, "text": "x" * 100, "image": None}
        for i in range(1, 20)
    ]
    pages += [
        {"source": "b.pdf", "page": i, "text": "x" * 100, "image": None}
        for i in range(1, 4)
    ]
    slices = st.slice_pages(pages, per_slice=8, max_chars=10_000)
    assert [len(s) for s in slices] == [8, 8, 3, 3]
    assert all(len({p["source"] for p in s}) == 1 for s in slices)
    assert sum(len(s) for s in slices) == len(pages)
    big = [
        {"source": "a.pdf", "page": i, "text": "x" * 6000, "image": None}
        for i in range(1, 4)
    ]
    assert [len(s) for s in st.slice_pages(big, per_slice=8, max_chars=10_000)] == [
        1,
        1,
        1,
    ]


# ── story normalization ─────────────────────────────────────────────────────


def _cards(n):
    return [
        {
            "id": f"c01_{i:02d}",
            "name": f"Card {i}",
            "kind": "result",
            "claim": "c",
            "pages": [i],
            "source": "a.pdf",
        }
        for i in range(1, n + 1)
    ]


def test_normalize_story_places_every_card_exactly_once():
    cards = _cards(5)
    story = {
        "central_question": "Q",
        "episodes": [
            {
                "title": "A",
                "question": "q",
                "payoff": "p",
                "cards": ["c01_01", "c01_02", "nope"],
            },
            {
                "title": "B",
                "question": "q",
                "payoff": "p",
                "cards": ["c01_02", "c01_03"],
            },
        ],
        "appendix": [{"card": "c01_04", "why_cut": "practice"}],
    }
    out = st.normalize_story(story, cards)
    assert [e["number"] for e in out["episodes"]] == [1, 2]
    assert out["episodes"][0]["cards"] == ["c01_01", "c01_02"]
    assert out["episodes"][1]["cards"] == ["c01_03"]  # duplicate stays with episode 1
    appendix = {a["card"]: a["why_cut"] for a in out["appendix"]}
    assert appendix == {"c01_04": "practice", "c01_05": "Not placed by the story pass."}
    assert out["coverage"] == {
        "cards_total": 5,
        "cards_in_episodes": 3,
        "cards_in_appendix": 2,
        "pages_read": 5,
    }


# ── craft lint ──────────────────────────────────────────────────────────────


def test_lint_accepts_a_story_shaped_episode():
    assert st.lint_beats(_good_beats()) == []


def test_lint_catches_lecture_shaped_episode():
    beats = _good_beats()
    beats[0]["role"] = "formalize"  # opens on a definition
    beats[0]["narration"] = (
        "In this video we will define the junction. [CUE] It is a boundary between p and n."
    )
    beats[-1]["role"] = "breathe"  # ends on a recap
    beats[-1]["narration"] = "Let's recap what we learned today about the junction."
    issues = " | ".join(st.lint_beats(beats))
    assert "beat 1 must be the hook" in issues
    assert "never asks" in issues
    assert "cliffhanger" in issues
    assert "formalizes before any intuition" in issues
    assert "in this video" in issues and "let's recap" in issues


def test_lint_counts_payoffs_and_beats():
    beats = _good_beats()
    beats[2]["role"] = "payoff"
    assert any("2 payoff beats" in i for i in st.lint_beats(beats))
    assert any("beats; an episode needs" in i for i in st.lint_beats(beats[:3]))


def test_final_episode_may_end_on_payoff():
    beats = _good_beats()[:-1]
    beats[-1]["role"] = "payoff"
    beats[-2]["role"] = "intuition"
    assert st.lint_beats(beats, final_episode=True) == []


# ── pass C rewrite on audit findings ────────────────────────────────────────


def _story_and_cards():
    cards = _cards(4)
    story = st.normalize_story(
        {
            "central_question": "Why?",
            "episodes": [
                {
                    "title": "A",
                    "question": "q",
                    "payoff": "p",
                    "cards": ["c01_01", "c01_02"],
                },
                {"title": "B", "question": "q2", "payoff": "p2", "cards": ["c01_03"]},
            ],
        },
        cards,
    )
    pages = [
        {"source": "a.pdf", "page": i, "text": f"page {i} text", "image": None}
        for i in range(1, 5)
    ]
    return story, cards, pages


def test_circular_logic_triggers_one_rewrite(monkeypatch):
    circular = {
        "issues": [
            {
                "beat": "beat_04",
                "kind": "circular",
                "severity": "must_fix",
                "problem": "assumes the right angle",
                "fix": "derive it",
            }
        ],
        "verdict": "revise",
    }
    fake = FakeLLM(
        beats=[_good_beats(), _good_beats()],
        audits=[circular, {"issues": [], "verdict": "ok"}],
    )
    monkeypatch.setattr(st, "chat", fake)
    story, cards, pages = _story_and_cards()
    sheet = st.write_episode(story, story["episodes"][0], cards, pages)
    roles = [c["role"] for c in fake.calls]
    assert roles == ["story_beats", "story_audit", "story_beats", "story_audit"]
    assert "assumes the right angle" in fake.calls[2]["user"]
    assert sheet["checks"]["revised"] is True and sheet["checks"]["audit"] == []


def test_clean_episode_is_not_rewritten(fake):
    story, cards, pages = _story_and_cards()
    sheet = st.write_episode(story, story["episodes"][0], cards, pages)
    assert [c["role"] for c in fake.calls] == ["story_beats", "story_audit"]
    assert sheet["checks"]["revised"] is False
    # The episode call carries the full text of its own source pages.
    assert (
        "page 1 text" in fake.calls[0]["user"]
        and "page 2 text" in fake.calls[0]["user"]
    )
    assert "page 3 text" not in fake.calls[0]["user"]


def test_rewrites_continue_until_clean(monkeypatch):
    must = {
        "issues": [
            {
                "beat": "beat_02",
                "kind": "factual",
                "severity": "must_fix",
                "problem": "p",
                "fix": "f",
            }
        ]
    }
    two = {"issues": [must["issues"][0], dict(must["issues"][0], beat="beat_03")]}
    fake = FakeLLM(beats=[_good_beats()] * 3, audits=[two, must, {"issues": []}])
    monkeypatch.setattr(st, "chat", fake)
    story, cards, pages = _story_and_cards()
    sheet = st.write_episode(story, story["episodes"][0], cards, pages)
    assert sheet["checks"]["rewrites"] == 2
    assert sheet["checks"]["problem_history"] == [2, 1, 0]
    assert sheet["checks"]["must_fix_left"] == 0


def test_rewrites_stop_at_the_limit(monkeypatch):
    must = {
        "issues": [
            {
                "beat": "beat_02",
                "kind": "factual",
                "severity": "must_fix",
                "problem": "p",
                "fix": "f",
            }
        ]
    }
    three = {"issues": [dict(must["issues"][0], beat=f"beat_0{i}") for i in (2, 3, 4)]}
    two = {"issues": three["issues"][:2]}
    fake = FakeLLM(beats=[_good_beats()] * 3, audits=[three, two, must])
    monkeypatch.setattr(st, "chat", fake)
    story, cards, pages = _story_and_cards()
    sheet = st.write_episode(story, story["episodes"][0], cards, pages, max_rewrites=1)
    assert sheet["checks"]["rewrites"] == 1 and sheet["checks"]["must_fix_left"] == 2
    assert [c["role"] for c in fake.calls].count("story_beats") == 2


def test_lint_rejects_appeals_to_the_source():
    beats = _good_beats()
    beats[3]["narration"] = (
        "The source tells us drift is unchanged. [CUE] So the arrows keep their length here."
    )
    assert any("the source tells us" in i for i in st.lint_beats(beats))


def test_a_worse_rewrite_does_not_end_the_loop(monkeypatch):
    must = {
        "issues": [
            {
                "beat": "beat_02",
                "kind": "factual",
                "severity": "must_fix",
                "problem": "p",
                "fix": "f",
            }
        ]
    }
    worse = {"issues": [must["issues"][0], dict(must["issues"][0], beat="beat_03")]}
    fake = FakeLLM(beats=[_good_beats()] * 3, audits=[must, worse, {"issues": []}])
    monkeypatch.setattr(st, "chat", fake)
    story, cards, pages = _story_and_cards()
    sheet = st.write_episode(story, story["episodes"][0], cards, pages)
    assert sheet["checks"]["problem_history"] == [1, 2, 0]
    assert sheet["checks"]["attempts"] == 2 and sheet["checks"]["rewrites"] == 1
    assert sheet["checks"]["must_fix_left"] == 0


def test_worse_rewrite_is_discarded(monkeypatch):
    bad = _good_beats()
    bad[0]["role"] = "formalize"
    must = {
        "issues": [
            {
                "beat": "beat_01",
                "kind": "factual",
                "severity": "must_fix",
                "problem": "p",
                "fix": "f",
            }
        ]
    }
    worse = {"issues": [must["issues"][0], dict(must["issues"][0], beat="beat_02")]}
    fake = FakeLLM(beats=[_good_beats(), bad], audits=[must, worse])
    monkeypatch.setattr(st, "chat", fake)
    story, cards, pages = _story_and_cards()
    sheet = st.write_episode(story, story["episodes"][0], cards, pages)
    assert sheet["checks"]["revised"] is False
    assert sheet["beats"][0]["role"] == "hook"


# ── emit ────────────────────────────────────────────────────────────────────


def test_storyboard_matches_pipeline_format():
    story, cards, pages = _story_and_cards()
    sheet = {
        "beats": _good_beats(),
        "check_yourself": {"question": "Q?", "answer": "A"},
        "checks": {},
    }
    plan = st.to_storyboard(story, story["episodes"][0], sheet)
    assert [s["id"] for s in plan["sections"]] == [
        f"section_{i:02d}" for i in range(1, 9)
    ]
    for s in plan["sections"]:
        assert "[CUE]" not in s["narration"]
        assert len(s["cues"]) == len(s["cue_word_indices"])
        assert s["beat"]["role"] in st.BEAT_ROLES
    assert plan["estimated_duration_seconds"] == sum(
        s["duration_seconds"] for s in plan["sections"]
    )
    assert plan["_story"]["episode"] == 1 and plan["_story"]["episodes_total"] == 2


# ── orchestration and cache ─────────────────────────────────────────────────


def test_plan_series_end_to_end_and_cache(tmp_path, fake):
    pdf = _make_pdf(tmp_path / "unit.pdf", n_pages=20)
    out = tmp_path / "plan"
    summary = st.plan_series([pdf], str(out), jobs=2)
    roles = [c["role"] for c in fake.calls]
    assert roles.count("story_map") == 3  # 20 pages / 8 per slice
    assert roles.count("story") == 1
    assert roles.count("story_beats") == 2 and roles.count("story_audit") == 2
    assert sorted(summary["episodes"]) == [1, 2]
    for name in (
        "pages.json",
        "cards.json",
        "story.json",
        "outline.md",
        "episode_01.json",
        "episode_02.md",
    ):
        assert (out / name).is_file(), name
    story = json.loads((out / "story.json").read_text())
    assert "bogus" not in story["episodes"][0]["cards"]
    assert story["coverage"]["cards_total"] == 6
    outline = (out / "outline.md").read_text()
    assert "Central question" in outline and "Study appendix" in outline

    # A second run reuses every stage.
    fake.calls.clear()
    st.plan_series([pdf], str(out))
    assert fake.calls == []

    # A hand-edited story is kept; redoing beats re-runs only pass C.
    story["episodes"][0]["title"] = "My better title"
    (out / "story.json").write_text(json.dumps(story))
    st.plan_series([pdf], str(out), redo="beats", episodes=[1])
    assert {c["role"] for c in fake.calls} == {"story_beats", "story_audit"}
    assert "My better title" in fake.calls[0]["user"]


def test_plan_only_stops_before_beats(tmp_path, fake):
    pdf = _make_pdf(tmp_path / "unit.pdf", n_pages=9)
    summary = st.plan_series([pdf], str(tmp_path / "p"), plan_only=True)
    assert summary["episodes"] == {}
    assert "story_beats" not in [c["role"] for c in fake.calls]


def test_install_episode_writes_plan_cache(tmp_path, fake, monkeypatch):
    from manimgen import paths

    pdf = _make_pdf(tmp_path / "unit.pdf", n_pages=9)
    out = tmp_path / "p"
    st.plan_series([pdf], str(out), episodes=[1])
    cache = tmp_path / "cache" / "plan.json"
    monkeypatch.setitem(paths._PATHS, "plan", str(cache))
    assert st.install_episode(str(out), 1) == str(cache)
    plan = json.loads(cache.read_text())
    assert plan["_topic_hash"].startswith("story-") and plan["sections"]


def test_cli_plan_only(tmp_path, fake, capsys):
    pdf = _make_pdf(tmp_path / "unit.pdf", n_pages=9)
    assert st.main([pdf, "--out", str(tmp_path / "p"), "--plan-only"]) == 0
    assert "Central question" in capsys.readouterr().out


# ── prompts ─────────────────────────────────────────────────────────────────


def test_prompts_carry_the_craft_and_honesty_rules():
    for text in (
        st.arc_system_prompt(),
        st.beats_system_prompt(),
        st.audit_system_prompt(),
    ):
        assert "{{" not in text
        assert "Question before answer" in text
        assert "Never assume what you are proving" in text
        assert "3-4-5" in text
    beats = st.beats_system_prompt()
    assert "Technique menu" in beats and "[CUE]" in beats and "§" in beats


def test_pdf_prompt_no_longer_hardcodes_the_lecture_template():
    path = os.path.join(
        os.path.dirname(st.__file__), "prompts", "planner_pdf_system.md"
    )
    text = open(path, encoding="utf-8").read()
    assert "Common mistakes / misconceptions" not in text
    assert "Summary / takeaways" not in text
    assert "Open on a question" in text


def test_replanned_story_removes_stale_episode_files(tmp_path, fake):
    pdf = _make_pdf(tmp_path / "unit.pdf", n_pages=9)
    out = tmp_path / "p"
    out.mkdir()
    for name in (
        "episode_07.json",
        "episode_07.md",
        "episode_07.beats.json",
        "notes.md",
    ):
        (out / name).write_text("{}")
    st.plan_series([pdf], str(out), plan_only=True)
    assert (
        not (out / "episode_07.json").exists() and not (out / "episode_07.md").exists()
    )
    assert not (out / "episode_07.beats.json").exists()
    assert (out / "notes.md").exists()
