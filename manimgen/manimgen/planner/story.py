"""Story Planner: whole course source -> a story-driven series of episode storyboards.

The PDF planner (``lesson_planner.plan_lesson_from_pdf``) reads at most the first
24,000 characters of a source and fills a fixed lecture template, so it makes a
lecture outline, not a story. This module plans a *series* instead, in passes
that each make small LLM calls with JSON output and cache their result on disk,
so a person can read or edit any stage before the next one runs:

  A. map    every page of every source (no character cap) -> concept cards,
            a slice of pages per call, slices in parallel
  B. story  all cards -> central question, hook, question chain, episode cut,
            study appendix, series visual language
  C. beats  one call per episode -> a beat sheet, then an honesty audit; a beat
            sheet with logic problems is rewritten once with the audit's notes
  emit      each beat sheet -> the storyboard JSON the pipeline already consumes
            (``sections`` with ``[CUE]`` narration and ``cues[]``), finished by
            ``lesson_planner._extract_cues`` exactly like the other planners

Scene writing, voice, timing, rendering and muxing are unchanged: ``--install N``
copies episode N to the plan cache and ``manimgen --resume`` renders it.

Usage (from ``manimgen/``)::

    python -m manimgen.planner.story LECTURE.pdf [MORE.pdf ...] --out DIR --plan-only
    python -m manimgen.planner.story LECTURE.pdf --out DIR            # all episodes
    python -m manimgen.planner.story LECTURE.pdf --out DIR --episode 1
    python -m manimgen.planner.story LECTURE.pdf --out DIR --install 1 && manimgen --resume
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

from manimgen.llm import chat
from manimgen.planner import lesson_planner as lp

logger = logging.getLogger(__name__)

_PROMPTS = os.path.join(os.path.dirname(__file__), "prompts")

# Pass A slicing. A slice is a few pages so each call sees whole arguments and
# stays small; a slice also closes early on characters so one dense page range
# cannot make a huge call. Diagram-heavy pages are sent as images too.
_PAGES_PER_SLICE = 8
_SLICE_MAX_CHARS = 14_000
_SPARSE_PAGE_CHARS = 350  # a page with less text than this is mostly a figure
_MAX_IMAGES_PER_SLICE = 4
_IMAGE_DPI = 80

# Beat sheet shape (craft rules: an episode is one question, 4 to 10 minutes).
_MIN_BEATS = 6
_MAX_BEATS = 16
BEAT_ROLES = (
    "hook",
    "question",
    "attempt",
    "intuition",
    "formalize",
    "payoff",
    "breathe",
    "cliffhanger",
)
# Phrases the craft rules ban from narration (lecture tics and recaps).
_BANNED_PHRASES = (
    "in this video",
    "in this episode we will",
    "let's recap",
    "let us recap",
    "to recap",
    "in summary",
    "to summarize",
    "we will now",
    "as we can see",
    "the source says",
    "the source tells us",
    "the slides say",
)

_DEFAULT_JOBS = 3


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def _read_prompt(name: str) -> str:
    with open(os.path.join(_PROMPTS, name), encoding="utf-8") as f:
        return f.read()


def _with_craft_rules(name: str) -> str:
    return _read_prompt(name).replace(
        "{{CRAFT_RULES}}", _read_prompt("story_craft_rules.md").strip()
    )


def map_system_prompt() -> str:
    return _read_prompt("story_map_system.md")


def arc_system_prompt() -> str:
    return _with_craft_rules("story_arc_system.md")


def beats_system_prompt() -> str:
    """Beat prompt plus the shared technique menu and visual rules.

    The beat sheet emits the same ``cues[]`` as the other planners, so the menu
    and the visual rules come from planner_system.md, never a copy.
    """
    topic_prompt = _read_prompt("planner_system.md")
    shared = "\n\n".join(
        lp._planner_section(topic_prompt, h)
        for h in ("## Technique menu", "## Rules for the `visual` field")
    )
    return f"{_with_craft_rules('story_beats_system.md').rstrip()}\n\n---\n\n{shared}\n"


def audit_system_prompt() -> str:
    return _with_craft_rules("story_audit_system.md")


# ---------------------------------------------------------------------------
# Reading the whole source
# ---------------------------------------------------------------------------


def _clean(text: str) -> str:
    text = re.sub(r"-\n(\w)", r"\1", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    text = "\n".join(ln for ln in lines if ln)
    return text.strip()


def load_pages(pdf_paths: list[str], with_images: bool = True) -> list[dict]:
    """Every page of every PDF, in order: ``{source, page, text, image}``.

    No page or character cap: this is the point of the story path. ``page`` is
    1-based within its source. ``image`` is a base64 PNG for pages that are
    mostly a figure (little text) and None otherwise.
    """
    try:
        import pymupdf
    except ImportError as e:  # pragma: no cover - dependency is in requirements
        raise ImportError("PyMuPDF is required: pip install pymupdf") from e

    pages: list[dict] = []
    for path in pdf_paths:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"PDF not found: {path!r}")
        name = os.path.basename(path)
        doc = pymupdf.open(path)
        try:
            for i, page in enumerate(doc):
                text = _clean(page.get_text() or "")
                image = None
                if with_images and len(text) < _SPARSE_PAGE_CHARS:
                    pix = page.get_pixmap(dpi=_IMAGE_DPI)
                    image = base64.b64encode(pix.tobytes("png")).decode("ascii")
                pages.append(
                    {"source": name, "page": i + 1, "text": text, "image": image}
                )
        finally:
            doc.close()
    if not any(p["text"] or p["image"] for p in pages):
        raise ValueError("No content could be extracted from the source PDFs.")
    return pages


def slice_pages(
    pages: list[dict],
    per_slice: int = _PAGES_PER_SLICE,
    max_chars: int = _SLICE_MAX_CHARS,
) -> list[list[dict]]:
    """Group consecutive pages into slices for pass A. Never splits a page and
    never mixes two sources in one slice."""
    slices: list[list[dict]] = []
    cur: list[dict] = []
    chars = 0
    for p in pages:
        n = len(p["text"])
        if cur and (
            len(cur) >= per_slice
            or chars + n > max_chars
            or p["source"] != cur[-1]["source"]
        ):
            slices.append(cur)
            cur, chars = [], 0
        cur.append(p)
        chars += n
    if cur:
        slices.append(cur)
    return slices


def _page_label(p: dict, multi_source: bool) -> str:
    return f"{p['source']} p. {p['page']}" if multi_source else f"p. {p['page']}"


def _slice_message(sl: list[dict], multi_source: bool) -> tuple[str, list[str]]:
    parts = [
        f"Source: {sl[0]['source']}, pages {sl[0]['page']} to {sl[-1]['page']}.",
        "Pages marked (figure) are also attached as images, in order.",
        "",
    ]
    images: list[str] = []
    for p in sl:
        tag = f"[{_page_label(p, multi_source)}]"
        has_img = p.get("image") and len(images) < _MAX_IMAGES_PER_SLICE
        if has_img:
            images.append(p["image"])
        parts.append(
            f"{tag}{' (figure)' if has_img else ''}\n{p['text'] or '(no text)'}"
        )
    return "\n\n".join(parts), images


# ---------------------------------------------------------------------------
# JSON calls
# ---------------------------------------------------------------------------


def _chat_json(system: str, user: str, *, role: str, images=None, check=None) -> dict:
    """One JSON call, re-asked once when the reply is unusable.

    ``check(obj)`` raises ValueError for a reply with the wrong shape.
    """
    last: Exception | None = None
    for attempt in range(2):
        msg = user
        if attempt:
            msg = (
                f"{user}\n\nYour previous reply could not be used: {last}. "
                "Return ONLY the complete JSON object, with no text before or after it."
            )
        raw = chat(
            system=system, user=msg, images=images or None, json_mode=True, role=role
        )
        try:
            obj = lp._parse_plan_json(raw)
            if check:
                check(obj)
            return obj
        except ValueError as e:
            last = e
            logger.warning(
                "[story] %s reply unusable (%s)%s",
                role,
                e,
                "" if attempt else ", re-asking once",
            )
    raise ValueError(f"{role}: no usable reply after a retry ({last})")


# ---------------------------------------------------------------------------
# Pass A: concept cards
# ---------------------------------------------------------------------------


def _check_cards(obj: dict) -> None:
    cards = obj.get("cards")
    if not isinstance(cards, list):
        raise ValueError("no 'cards' list")
    for c in cards:
        if not isinstance(c, dict) or not str(c.get("name", "")).strip():
            raise ValueError("a card has no name")


def _norm_pages(value) -> list[int]:
    out = []
    for v in value if isinstance(value, list) else [value]:
        try:
            out.append(int(str(v).split()[-1].strip("p.[] ")))
        except (ValueError, IndexError):
            continue
    return sorted(set(out))


def map_slice(sl: list[dict], index: int, multi_source: bool) -> list[dict]:
    """Pass A on one slice. Card ids are assigned here (``cNN_MM``), never by the LLM."""
    user, images = _slice_message(sl, multi_source)
    obj = _chat_json(
        map_system_prompt(), user, role="story_map", images=images, check=_check_cards
    )
    cards = []
    for k, c in enumerate(obj["cards"], start=1):
        card = {
            "id": f"c{index:02d}_{k:02d}",
            "name": str(c.get("name", "")).strip(),
            "kind": str(c.get("kind", "")).strip() or "mechanism",
            "claim": str(c.get("claim", "")).strip(),
            "why": str(c.get("why", "")).strip(),
            "equations": [str(e) for e in c.get("equations") or [] if str(e).strip()],
            "numbers": [str(e) for e in c.get("numbers") or [] if str(e).strip()],
            "figure": str(c.get("figure", "") or "").strip(),
            "prerequisites": [
                str(e) for e in c.get("prerequisites") or [] if str(e).strip()
            ],
            "pages": _norm_pages(c.get("pages") or []) or [p["page"] for p in sl],
            "source": sl[0]["source"],
        }
        cards.append(card)
    return cards


def _card_line(c: dict) -> str:
    bits = [f"{c['id']} [{c['kind']}] {c['name']}: {c['claim']}"]
    if c.get("why"):
        bits.append(f"  why: {c['why']}")
    if c.get("equations"):
        bits.append("  eq: " + "; ".join(c["equations"]))
    if c.get("numbers"):
        bits.append("  numbers: " + "; ".join(c["numbers"]))
    if c.get("figure"):
        bits.append(f"  figure: {c['figure']}")
    if c.get("prerequisites"):
        bits.append("  needs: " + ", ".join(c["prerequisites"]))
    bits.append(f"  pages: {c['source']} {', '.join(map(str, c['pages']))}")
    return "\n".join(bits)


# ---------------------------------------------------------------------------
# Pass B: the story
# ---------------------------------------------------------------------------


def _check_story_shape(obj: dict) -> None:
    eps = obj.get("episodes")
    if not isinstance(eps, list) or not eps:
        raise ValueError("no 'episodes' list")
    if not str(obj.get("central_question", "")).strip():
        raise ValueError("no 'central_question'")
    for i, ep in enumerate(eps, start=1):
        if not isinstance(ep, dict):
            raise ValueError(f"episode {i} is not an object")
        for key in ("title", "question", "payoff"):
            if not str(ep.get(key, "")).strip():
                raise ValueError(f"episode {i} has no {key!r}")


def normalize_story(story: dict, cards: list[dict]) -> dict:
    """Make the story consistent with the cards, deterministically.

    Episodes are renumbered 1..N, unknown card ids are dropped, a card used by
    two episodes stays with the first, and every card the story placed nowhere
    goes to the appendix (so nothing in the source silently disappears).
    Adds ``coverage`` with the counts and the pages of each episode.
    """
    by_id = {c["id"]: c for c in cards}
    placed: set[str] = set()
    for n, ep in enumerate(story["episodes"], start=1):
        ep["number"] = n
        kept = []
        for cid in ep.get("cards") or []:
            cid = str(cid)
            if cid in by_id and cid not in placed:
                kept.append(cid)
                placed.add(cid)
        ep["cards"] = kept
        ep["pages"] = sorted({p for cid in kept for p in by_id[cid]["pages"]})
        try:
            ep["target_minutes"] = float(ep.get("target_minutes") or 6)
        except (TypeError, ValueError):
            ep["target_minutes"] = 6.0
    appendix = []
    for item in story.get("appendix") or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("card", ""))
        if cid in by_id and cid not in placed:
            appendix.append({"card": cid, "why_cut": str(item.get("why_cut", ""))})
            placed.add(cid)
    for c in cards:
        if c["id"] not in placed:
            appendix.append(
                {"card": c["id"], "why_cut": "Not placed by the story pass."}
            )
    story["appendix"] = appendix
    in_episodes = sum(len(ep["cards"]) for ep in story["episodes"])
    story["coverage"] = {
        "cards_total": len(cards),
        "cards_in_episodes": in_episodes,
        "cards_in_appendix": len(appendix),
        "pages_read": len({(c["source"], p) for c in cards for p in c["pages"]}),
    }
    return story


def find_story(
    cards: list[dict], known: str = "", scope: str = "", audience: str = ""
) -> dict:
    user_parts = [f"Concept cards for the whole source ({len(cards)} cards):", ""]
    user_parts += [_card_line(c) for c in cards]
    if audience:
        user_parts += ["", f"Audience: {audience}"]
    if known:
        user_parts += ["", f"The viewer already knows (skip it): {known}"]
    if scope:
        user_parts += ["", f"Exam scope the chain must cover: {scope}"]
    story = _chat_json(
        arc_system_prompt(),
        "\n".join(user_parts),
        role="story",
        check=_check_story_shape,
    )
    return normalize_story(story, cards)


# ---------------------------------------------------------------------------
# Pass C: beat sheets
# ---------------------------------------------------------------------------


def _check_beats_shape(obj: dict) -> None:
    beats = obj.get("beats")
    if not isinstance(beats, list) or not beats:
        raise ValueError("no 'beats' list")
    for i, b in enumerate(beats, start=1):
        if not isinstance(b, dict):
            raise ValueError(f"beat {i} is not an object")
        if not str(b.get("narration", "")).strip():
            raise ValueError(f"beat {i} has no narration")


def lint_beats(beats: list[dict], final_episode: bool = False) -> list[str]:
    """Deterministic craft checks on a beat sheet. Returns problems, [] when clean."""
    issues: list[str] = []
    if not beats:
        return ["no beats"]
    roles = [str(b.get("role", "")).strip().lower() for b in beats]
    if not (_MIN_BEATS <= len(beats) <= _MAX_BEATS):
        issues.append(
            f"{len(beats)} beats; an episode needs {_MIN_BEATS} to {_MAX_BEATS}"
        )
    for i, r in enumerate(roles, start=1):
        if r not in BEAT_ROLES:
            issues.append(f"beat {i} has unknown role {r!r}")
    if roles[0] != "hook":
        issues.append("beat 1 must be the hook")
    first = str(beats[0].get("narration", ""))
    if "?" not in first:
        issues.append("the hook beat never asks the episode's question out loud")
    payoffs = roles.count("payoff")
    if payoffs != 1:
        issues.append(f"{payoffs} payoff beats; an episode has exactly one")
    if not final_episode and roles[-1] != "cliffhanger":
        issues.append(
            "the last beat must be a cliffhanger that poses the next question"
        )
    if roles[-1] == "cliffhanger" and "?" not in str(beats[-1].get("narration", "")):
        issues.append("the cliffhanger beat asks no question")
    seen_intuition = False
    for i, r in enumerate(roles, start=1):
        if r == "intuition":
            seen_intuition = True
        if r == "formalize" and not seen_intuition:
            issues.append(f"beat {i} formalizes before any intuition beat")
            break
    for i, b in enumerate(beats, start=1):
        if not str(b.get("takeaway", "")).strip():
            issues.append(f"beat {i} has no one-sentence takeaway")
        low = str(b.get("narration", "")).lower()
        for phrase in _BANNED_PHRASES:
            if phrase in low:
                issues.append(f"beat {i} narration uses banned phrase {phrase!r}")
    return issues


def _episode_message(
    story: dict, ep: dict, cards: list[dict], pages: list[dict]
) -> str:
    by_id = {c["id"]: c for c in cards}
    eps = story["episodes"]
    n = ep["number"]
    prev_ep = eps[n - 2] if n > 1 else None
    next_ep = eps[n] if n < len(eps) else None
    chain = story.get("question_chain") or []
    steps = set(ep.get("chain_steps") or [])
    lines = [
        f"SERIES: {story.get('series_title', '')}",
        f"Audience: {story.get('audience', '')}",
        f"Central question: {story['central_question']}",
        f"Series payoff: {story.get('payoff', '')}",
        f"Visual language: {json.dumps(story.get('visual_language') or {})}",
        f"Running example (reuse these numbers): {story.get('running_example', '')}",
        "",
        "Episodes: " + " | ".join(f"{e['number']}. {e['title']}" for e in eps),
        "",
        f"THIS EPISODE: {n} of {len(eps)}: {ep['title']}",
        f"Question: {ep['question']}",
        f"Hook: {ep.get('hook', '')}",
        f"Payoff: {ep['payoff']}",
        f"Cliffhanger: {ep.get('cliffhanger', '')}",
        f"Target length: about {ep['target_minutes']:g} minutes",
    ]
    if n == 1 and story.get("hook"):
        lines.append(f"Series hook (use it in beat 1): {json.dumps(story['hook'])}")
    if prev_ep:
        lines.append(
            f"Previous episode ended on: {prev_ep.get('cliffhanger', '')} "
            "(open by picking this up; you may reuse its recurring objects)"
        )
    if next_ep is None:
        lines.append("This is the FINAL episode: close the loop on the series hook.")
    if steps:
        lines += ["", "Question chain steps in this episode:"]
        for s in chain:
            if isinstance(s, dict) and s.get("step") in steps:
                lines.append(
                    f"  {s['step']}. Q: {s.get('question', '')}  A: {s.get('answer', '')}"
                )
    lines += ["", "Concept cards for this episode:"]
    lines += [_card_line(by_id[cid]) for cid in ep["cards"] if cid in by_id]
    wanted = {
        (by_id[cid]["source"], pg)
        for cid in ep["cards"]
        if cid in by_id
        for pg in by_id[cid]["pages"]
    }
    src_pages = [p for p in pages if (p["source"], p["page"]) in wanted]
    if src_pages:
        lines += ["", "--- SOURCE PAGES ---"]
        lines += [f"[{p['source']} p. {p['page']}]\n{p['text']}" for p in src_pages]
        lines.append("--- END SOURCE PAGES ---")
    return "\n".join(lines)


def _audit(beat_sheet: dict, context: str) -> dict:
    user = f"{context}\n\n--- BEAT SHEET ---\n{json.dumps(beat_sheet, indent=1)}\n--- END BEAT SHEET ---"

    def check(obj):
        if not isinstance(obj.get("issues", []), list):
            raise ValueError("'issues' is not a list")

    try:
        return _chat_json(audit_system_prompt(), user, role="story_audit", check=check)
    except ValueError as e:
        logger.warning("[story] audit failed (%s); keeping the beat sheet unaudited", e)
        return {"issues": [], "verdict": "unaudited"}


def _must_fix(audit: dict) -> list[dict]:
    return [
        i
        for i in audit.get("issues") or []
        if isinstance(i, dict) and str(i.get("severity", "")).lower() == "must_fix"
    ]


_MAX_REWRITES = 2


def _rewrite_notes(must: list[dict], lint: list[str]) -> str:
    notes = [
        f"- [{i.get('kind')}] {i.get('beat')}: {i.get('problem')} Fix: {i.get('fix')}"
        for i in must
    ]
    notes += [f"- [craft] {x}" for x in lint]
    return "\n".join(notes)


def write_episode(
    story: dict,
    ep: dict,
    cards: list[dict],
    pages: list[dict],
    max_rewrites: int = _MAX_REWRITES,
) -> dict:
    """Pass C for one episode: beat sheet, audit, up to ``max_rewrites`` rewrites.

    A rewrite happens while the audit finds a ``must_fix`` problem (circular
    logic, result before reason, misleading hook, factual error) or the
    deterministic lint finds a craft problem. Each rewrite sees the current
    best sheet and its problems, and is kept only if it has fewer must-fix
    plus lint problems. A rewrite that is not better is dropped and the next
    attempt starts again from the best sheet (audits are noisy, so one bad
    rewrite says little).
    """
    final = ep["number"] == len(story["episodes"])
    context = _episode_message(story, ep, cards, pages)
    system = beats_system_prompt()
    sheet = _chat_json(system, context, role="story_beats", check=_check_beats_shape)
    lint = lint_beats(sheet["beats"], final)
    audit = _audit(sheet, context)
    must = _must_fix(audit)
    rewrites = 0
    attempts = 0
    history = [len(must) + len(lint)]
    while (must or lint) and attempts < max_rewrites:
        attempts += 1
        retry_user = (
            f"{context}\n\nYour current beat sheet is below. A reviewer found these "
            "problems; fix every one, without introducing new ones, and return the "
            "complete corrected beat sheet.\n"
            + _rewrite_notes(must, lint)
            + f"\n\n--- CURRENT BEAT SHEET ---\n{json.dumps(sheet, indent=1)}"
        )
        try:
            candidate = _chat_json(
                system, retry_user, role="story_beats", check=_check_beats_shape
            )
        except ValueError as e:
            logger.warning(
                "[story] episode %d rewrite failed (%s); keeping the best draft",
                ep["number"],
                e,
            )
            break
        new_lint = lint_beats(candidate["beats"], final)
        new_audit = _audit(candidate, context)
        new_must = _must_fix(new_audit)
        score = len(new_must) + len(new_lint)
        history.append(score)
        if score >= len(must) + len(lint):
            logger.warning(
                "[story] episode %d rewrite %d not better (%d problems vs %d); "
                "keeping the earlier draft",
                ep["number"],
                attempts,
                score,
                len(must) + len(lint),
            )
            continue
        sheet, lint, audit, must = candidate, new_lint, new_audit, new_must
        rewrites += 1
    if must or lint:
        logger.warning(
            "[story] episode %d still has %d must-fix and %d craft problem(s); "
            "review its beat sheet before rendering",
            ep["number"],
            len(must),
            len(lint),
        )
    sheet["checks"] = {
        "lint": lint,
        "audit": audit.get("issues") or [],
        "verdict": audit.get("verdict", ""),
        "revised": rewrites > 0,
        "rewrites": rewrites,
        "attempts": attempts,
        "problem_history": history,
        "must_fix_left": len(must),
    }
    return sheet


# ---------------------------------------------------------------------------
# Emit: beat sheet -> pipeline storyboard
# ---------------------------------------------------------------------------


def to_storyboard(story: dict, ep: dict, sheet: dict) -> dict:
    """Turn a beat sheet into the storyboard the pipeline consumes.

    One beat is one section. The story metadata rides along in ``_story`` and in
    each section's ``beat``; the pipeline ignores keys it does not read.
    """
    sections = []
    for i, b in enumerate(sheet["beats"], start=1):
        try:
            dur = float(b.get("duration_seconds") or 35)
        except (TypeError, ValueError):
            dur = 35.0
        sections.append(
            {
                "id": f"section_{i:02d}",
                "title": str(b.get("title") or b.get("takeaway") or f"Beat {i}"),
                "narration": str(b["narration"]),
                "cues": b.get("cues") or [],
                "duration_seconds": max(20.0, min(60.0, dur)),
                "source_confidence": str(b.get("source_confidence") or "medium"),
                "beat": {
                    "role": b.get("role", ""),
                    "takeaway": b.get("takeaway", ""),
                    "visual_metaphor": b.get("visual_metaphor", ""),
                    "persists": b.get("persists") or [],
                    "pages": _norm_pages(b.get("pages") or []),
                },
            }
        )
    plan = {
        "title": f"{story.get('series_title') or 'Series'}, episode {ep['number']}: {ep['title']}",
        "estimated_duration_seconds": sum(s["duration_seconds"] for s in sections),
        "sections": sections,
    }
    lp._check_plan_shape(plan)
    plan = lp._extract_cues(plan)
    plan["_story"] = {
        "series_title": story.get("series_title", ""),
        "central_question": story.get("central_question", ""),
        "episode": ep["number"],
        "episodes_total": len(story["episodes"]),
        "question": ep["question"],
        "payoff": ep["payoff"],
        "cliffhanger": ep.get("cliffhanger", ""),
        "check_yourself": sheet.get("check_yourself") or {},
        "checks": sheet.get("checks") or {},
    }
    return plan


# ---------------------------------------------------------------------------
# Readable outputs
# ---------------------------------------------------------------------------


def outline_markdown(story: dict, cards: list[dict]) -> str:
    by_id = {c["id"]: c for c in cards}
    hook = story.get("hook") or {}
    out = [
        f"# {story.get('series_title', 'Series')}",
        "",
        f"**Central question:** {story['central_question']}",
        "",
        f"**Hook:** {hook.get('setup', '')} {hook.get('question', '')}".rstrip(),
        "",
        f"**Payoff:** {story.get('payoff', '')}",
        "",
        "## Question chain",
        "",
    ]
    for s in story.get("question_chain") or []:
        if isinstance(s, dict):
            out.append(
                f"{s.get('step')}. {s.get('question', '')} *{s.get('answer', '')}*"
            )
    out += ["", f"## Episodes ({len(story['episodes'])})", ""]
    for ep in story["episodes"]:
        pages = ep.get("pages") or []
        span = f"pages {pages[0]} to {pages[-1]}" if pages else "no pages"
        out += [
            f"### {ep['number']}. {ep['title']} (about {ep['target_minutes']:g} min, {span})",
            "",
            f"- Question: {ep['question']}",
            f"- Payoff: {ep['payoff']}",
            f"- Cliffhanger: {ep.get('cliffhanger', '')}",
            f"- Cards: {', '.join(by_id[c]['name'] for c in ep['cards'] if c in by_id)}",
            "",
        ]
    out += ["## Study appendix (not in the videos)", ""]
    for item in story.get("appendix") or []:
        c = by_id.get(item["card"])
        if c:
            out.append(
                f"- {c['name']} (p. {', '.join(map(str, c['pages']))}): {item['why_cut']}"
            )
    cov = story.get("coverage") or {}
    out += [
        "",
        f"Coverage: {cov.get('cards_in_episodes', 0)} of {cov.get('cards_total', 0)} "
        f"concept cards in episodes, {cov.get('cards_in_appendix', 0)} in the appendix, "
        f"{cov.get('pages_read', 0)} source pages referenced.",
    ]
    return "\n".join(out) + "\n"


def episode_markdown(plan: dict) -> str:
    st = plan.get("_story") or {}
    out = [
        f"# {plan['title']}",
        "",
        f"**Question:** {st.get('question', '')}",
        "",
        f"**Payoff:** {st.get('payoff', '')}",
        "",
        f"About {plan['estimated_duration_seconds'] / 60:.1f} min, {len(plan['sections'])} beats.",
        "",
        "| # | Role | Takeaway | Picture | Pages |",
        "|---|---|---|---|---|",
    ]
    for i, s in enumerate(plan["sections"], start=1):
        b = s.get("beat") or {}
        cells = [
            str(i),
            str(b.get("role", "")),
            str(b.get("takeaway", "")),
            str(b.get("visual_metaphor", "")),
            ", ".join(map(str, b.get("pages") or [])),
        ]
        out.append(
            "| "
            + " | ".join(c.replace("|", "/").replace("\n", " ") for c in cells)
            + " |"
        )
    cy = st.get("check_yourself") or {}
    if cy.get("question"):
        out += [
            "",
            f"**Check yourself:** {cy['question']}",
            "",
            f"*Answer:* {cy.get('answer', '')}",
        ]
    checks = st.get("checks") or {}
    out += ["", "## Checks", ""]
    out.append(
        f"- Rewrites after audit: {checks.get('rewrites', int(bool(checks.get('revised'))))}"
        f", problems per draft: {checks.get('problem_history', '-')}"
    )
    out.append(f"- Must-fix issues left: {checks.get('must_fix_left', '-')}")
    for x in checks.get("lint") or []:
        out.append(f"- Craft: {x}")
    for i in checks.get("audit") or []:
        if isinstance(i, dict):
            out.append(
                f"- Audit ({i.get('severity')}, {i.get('kind')}, {i.get('beat')}): {i.get('problem')}"
            )
    if not (checks.get("lint") or checks.get("audit")):
        out.append("- No open issues.")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Orchestration with an on-disk cache per stage
# ---------------------------------------------------------------------------


def _hash(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:16]


def _load(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _dump(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if isinstance(obj, str):
            f.write(obj)
        else:
            json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


_STAGES = ("map", "story", "beats")
_EPISODE_FILE = re.compile(r"^episode_(\d+)\.(json|beats\.json|md)$")


def _remove_stale_episodes(out_dir: str, count: int) -> None:
    """Delete episode files numbered above ``count`` left by an earlier story.

    A re-planned story can have fewer episodes; an old episode_06.json must not
    be installable next to a five-episode outline.
    """
    for name in os.listdir(out_dir):
        m = _EPISODE_FILE.match(name)
        if m and int(m.group(1)) > count:
            os.remove(os.path.join(out_dir, name))
            logger.info(
                "[story] Removed stale %s (the story now has %d episodes)", name, count
            )


def plan_series(
    pdf_paths: list[str],
    out_dir: str,
    *,
    plan_only: bool = False,
    episodes: list[int] | None = None,
    known: str = "",
    scope: str = "",
    audience: str = "",
    redo: str | None = None,
    jobs: int = _DEFAULT_JOBS,
    max_rewrites: int = _MAX_REWRITES,
) -> dict:
    """Run the passes, reusing every cached stage that is still valid.

    ``redo`` names the first stage to recompute (``map``, ``story`` or
    ``beats``); later stages are recomputed too. A hand-edited ``story.json``
    is kept unless the story stage is redone. Returns a summary dict.
    """
    if redo and redo not in _STAGES:
        raise ValueError(f"redo must be one of {_STAGES}")
    redo_from = _STAGES.index(redo) if redo else len(_STAGES)
    os.makedirs(out_dir, exist_ok=True)
    pages = load_pages(pdf_paths)
    multi = len({p["source"] for p in pages}) > 1
    _dump(
        os.path.join(out_dir, "pages.json"),
        [{k: v for k, v in p.items() if k != "image"} for p in pages],
    )
    logger.info(
        "[story] Read %d pages, %d characters, from %d source(s); nothing truncated",
        len(pages),
        sum(len(p["text"]) for p in pages),
        len(pdf_paths),
    )

    # Pass A, slices in parallel, each cached by its content and the prompt.
    slices = slice_pages(pages)
    map_prompt_hash = _hash(map_system_prompt())

    def run_slice(idx_sl):
        idx, sl = idx_sl
        path = os.path.join(out_dir, "cards", f"slice_{idx:02d}.json")
        key = _hash(
            map_prompt_hash, *(f"{p['source']}|{p['page']}|{p['text']}" for p in sl)
        )
        if redo_from > 0 and os.path.isfile(path):
            cached = _load(path)
            if cached.get("key") == key:
                return cached["cards"]
        cards = map_slice(sl, idx, multi)
        _dump(path, {"key": key, "pages": [p["page"] for p in sl], "cards": cards})
        return cards

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        per_slice = list(pool.map(run_slice, enumerate(slices, start=1)))
    cards = [c for group in per_slice for c in group]
    _dump(os.path.join(out_dir, "cards.json"), cards)
    logger.info(
        "[story] Pass A: %d concept cards from %d slices", len(cards), len(slices)
    )

    # Pass B.
    story_path = os.path.join(out_dir, "story.json")
    if redo_from > 1 and os.path.isfile(story_path):
        story = normalize_story(_load(story_path), cards)
        logger.info("[story] Pass B: reusing %s", story_path)
    else:
        story = find_story(cards, known=known, scope=scope, audience=audience)
    _dump(story_path, story)
    _dump(os.path.join(out_dir, "outline.md"), outline_markdown(story, cards))
    _remove_stale_episodes(out_dir, len(story["episodes"]))
    logger.info(
        "[story] Pass B: %d episode(s): %s",
        len(story["episodes"]),
        "; ".join(e["title"] for e in story["episodes"]),
    )
    summary = {
        "out_dir": out_dir,
        "pages": len(pages),
        "cards": len(cards),
        "story": story,
        "episodes": {},
    }
    if plan_only:
        return summary

    # Pass C, one episode per worker.
    wanted = episodes or [e["number"] for e in story["episodes"]]
    by_num = {e["number"]: e for e in story["episodes"]}
    unknown = [n for n in wanted if n not in by_num]
    if unknown:
        raise ValueError(f"no episode(s) {unknown}; the story has {len(by_num)}")

    def run_episode(n: int):
        ep = by_num[n]
        sb_path = os.path.join(out_dir, f"episode_{n:02d}.json")
        if redo_from > 2 and os.path.isfile(sb_path):
            return n, _load(sb_path)
        sheet = write_episode(story, ep, cards, pages, max_rewrites=max_rewrites)
        _dump(os.path.join(out_dir, f"episode_{n:02d}.beats.json"), sheet)
        plan = to_storyboard(story, ep, sheet)
        _dump(sb_path, plan)
        _dump(os.path.join(out_dir, f"episode_{n:02d}.md"), episode_markdown(plan))
        return n, plan

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for n, plan in pool.map(run_episode, wanted):
            summary["episodes"][n] = plan
            logger.info(
                "[story] Pass C: episode %d: %d beats", n, len(plan["sections"])
            )
    return summary


def install_episode(out_dir: str, number: int) -> str:
    """Copy episode ``number`` to the pipeline's plan cache for ``manimgen --resume``."""
    from manimgen import paths

    path = os.path.join(out_dir, f"episode_{number:02d}.json")
    plan = _load(path)
    lp._check_plan_shape(plan)
    with open(path, "rb") as f:
        plan["_topic_hash"] = "story-" + hashlib.sha256(f.read()).hexdigest()
    dest = paths.plan_cache()
    _dump(dest, plan)
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m manimgen.planner.story",
        description="Plan a story-driven series of episodes from whole course PDFs.",
    )
    parser.add_argument(
        "pdfs", nargs="*", help="One or more PDFs (a unit, or a paper plus background)"
    )
    parser.add_argument(
        "--out", required=True, help="Folder for the cached stages and episode plans"
    )
    parser.add_argument(
        "--plan-only", action="store_true", help="Stop after the series outline"
    )
    parser.add_argument(
        "--episode",
        type=int,
        action="append",
        help="Write only this episode (repeatable)",
    )
    parser.add_argument(
        "--known", default="", help="What the viewer already knows; the story skips it"
    )
    parser.add_argument(
        "--scope", default="", help="Exam scope the question chain must cover"
    )
    parser.add_argument("--audience", default="", help="Who the series is for")
    parser.add_argument("--redo", choices=_STAGES, help="Recompute from this stage on")
    parser.add_argument(
        "--jobs", type=int, default=_DEFAULT_JOBS, help="Parallel LLM calls"
    )
    parser.add_argument(
        "--max-rewrites",
        type=int,
        default=_MAX_REWRITES,
        help="Rewrites per episode while the audit finds must-fix problems",
    )
    parser.add_argument(
        "--install",
        type=int,
        metavar="N",
        help="Copy episode N to the plan cache, then run `manimgen --resume`",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.install:
        dest = install_episode(args.out, args.install)
        print(
            f"Episode {args.install} installed at {dest}. Render it with: manimgen --resume"
        )
        return 0
    if not args.pdfs:
        parser.error("give at least one PDF (or --install N)")
    summary = plan_series(
        args.pdfs,
        args.out,
        plan_only=args.plan_only,
        episodes=args.episode,
        known=args.known,
        scope=args.scope,
        audience=args.audience,
        redo=args.redo,
        jobs=args.jobs,
        max_rewrites=args.max_rewrites,
    )
    story = summary["story"]
    print(f"\n{story.get('series_title', '')}: {len(story['episodes'])} episode(s)")
    print(f"Central question: {story['central_question']}")
    for ep in story["episodes"]:
        print(f"  {ep['number']}. {ep['title']}: {ep['question']}")
    print(f"\nOutline: {os.path.join(args.out, 'outline.md')}")
    for n in sorted(summary["episodes"]):
        print(f"Episode {n}: {os.path.join(args.out, f'episode_{n:02d}.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
