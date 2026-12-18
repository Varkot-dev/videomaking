import logging
import math
import os
import re
import textwrap

from manimgen import paths, timing
from manimgen.utils import safe_section_id
from manimgen.validator.render_command import run_manimgl
from manimgen.validator.scene_ast_gate import inspect_scene_code

logger = logging.getLogger(__name__)

# Fallback card that still teaches: the section title and its narration as
# bullet points, revealed one at a time while the narration plays. Always
# renderable, no LLM call (I8 · reach floor). font_size values are from the
# canonical type scale (I4). The text is inserted with repr(), never as code.
FALLBACK_TEMPLATE = """from manimlib import *

class FallbackScene(Scene):
    def construct(self):
        title = Text({title!r}, font_size=36, color=WHITE).to_edge(UP, buff=0.7)
        if title.get_width() > 12.5:
            title.set_width(12.5)
        rule = Line(LEFT * 6, RIGHT * 6, color=GREY_B, stroke_width=1.5)
        rule.next_to(title, DOWN, buff=0.3)
        points = VGroup(*[Text(line, font_size=28, color=GREY_A) for line in {bullets!r}])
        points.arrange(DOWN, aligned_edge=LEFT, buff=0.45)
        if points.get_width() > 12.5:
            points.set_width(12.5)
        if points.get_height() > 5.2:
            points.set_height(5.2)
        points.next_to(rule, DOWN, buff=0.5)
        self.play(Write(title), ShowCreation(rule), run_time=1.0)
        for point in points:
            self.play(FadeIn(point, shift=0.2 * RIGHT), run_time=0.6)
            self.wait({step_wait})
        self.play(*[FadeOut(m) for m in self.mobjects], run_time=0.8)
"""


# The same card for a vertical short: the frame is 4.5 units wide, so text is
# smaller, width-guarded, and placed in the area the Shorts UI leaves clear.
FALLBACK_TEMPLATE_SHORT = """from manimlib import *

class FallbackScene(Scene):
    def construct(self):
        title = Text({title!r}, font_size=28, color=WHITE)
        points = VGroup(*[Text(line, font_size=22, color=GREY_A) for line in {bullets!r}])
        points.arrange(DOWN, aligned_edge=LEFT, buff=0.3)
        for mob in (title, points):
            if mob.get_width() > 3.3:
                mob.set_width(3.3)
        if points.get_height() > 4.0:
            points.set_height(4.0)
        title.move_to([-0.3, 2.4, 0])
        rule = Line(LEFT * 1.5, RIGHT * 1.5, color=GREY_B, stroke_width=1.5)
        rule.next_to(title, DOWN, buff=0.3)
        points.next_to(rule, DOWN, buff=0.4)
        self.play(Write(title), ShowCreation(rule), run_time=1.0)
        for point in points:
            self.play(FadeIn(point, shift=0.2 * RIGHT), run_time=0.6)
            self.wait({step_wait})
"""

_MAX_BULLETS = 4
_BULLET_WRAP = 48
_BULLET_WRAP_SHORT = 26


def _estimate_hold(section: dict) -> int:
    """Match fallback hold duration to narration length so muxing doesn't distort."""
    narration = section.get("narration", "")
    if narration:
        words = len(narration.split())
        return max(5, math.ceil(words / 130 * 60))
    # Formatted into scene source unquoted, so it must be a plain number: a
    # string from a hand-edited or resumed plan.json would be injected as code.
    try:
        return max(1, min(600, math.ceil(float(section.get("duration_seconds", 10)))))
    except (TypeError, ValueError):
        return 10


def fallback_scene(section: dict) -> str | None:
    """Generate and render a deterministic fallback scene (no LLM call)."""
    scenes_dir = paths.scenes_dir()
    os.makedirs(scenes_dir, exist_ok=True)

    hold_seconds = _estimate_hold(section)
    # Defense in depth: sanitize the id again at this filesystem sink. The
    # resume path can load a plan.json that bypassed parse-time sanitization,
    # and this sink writes a .py file manimgl then executes.
    safe_id = safe_section_id(section)
    scene_path = os.path.join(scenes_dir, f"{safe_id}_fallback.py")
    class_name = f"{safe_id.replace('_', ' ').title().replace(' ', '')}FallbackScene"
    section_num = _section_num(section)
    bullets = _narration_bullets(section)
    title = section["title"]
    if len(title) > 52:
        title = title[:49] + "..."
    code = _fallback_code(class_name, section_num, title, bullets, hold_seconds)
    gate = inspect_scene_code(code)
    if not gate.ok:
        # The text came from the plan (e.g. a URL in the title). Show neutral
        # text rather than lose the section; run_manimgl gates the file anyway.
        logger.warning(
            "[fallback] title text rejected by the scene safety gate (%s); "
            "using generic text",
            "; ".join(gate.findings),
        )
        code = _fallback_code(
            class_name,
            section_num,
            f"Section {section_num}",
            ["Visual overview"],
            hold_seconds,
        )

    with open(scene_path, "w", encoding="utf-8") as f:
        f.write(code)

    with timing.context("fallback render"):
        result = run_manimgl(
            scene_path, class_name, timeout=paths.render_timeout("fallback")
        )
    if result.ok:
        return result.video_path

    # deterministic fallback has no second strategy; fail fast
    logger.warning(
        "[fallback] render failed for %s: %s",
        class_name,
        (result.stderr or "").strip()[-300:],
    )
    return None


def _fallback_code(
    class_name: str,
    section_num: str,
    title: str,
    bullets: list[str] | str,
    hold_seconds: int,
) -> str:
    """Scene source for the fallback card. ``section_num`` is kept for callers."""
    if isinstance(bullets, str):
        bullets = [bullets]
    bullets = [b for b in bullets if b.strip()] or ["Visual overview"]
    # The card lasts about as long as the old one: hold + 3.1 s in landscape.
    # Title 1.0 s and fade-out 0.8 s; the rest is split across the bullets.
    per_bullet = (hold_seconds + 1.3) / len(bullets)
    step_wait = round(max(0.3, per_bullet - 0.6), 2)
    template = FALLBACK_TEMPLATE_SHORT if paths.is_short() else FALLBACK_TEMPLATE
    code = template.format(title=title, bullets=bullets, step_wait=step_wait)
    return code.replace("class FallbackScene(Scene):", f"class {class_name}(Scene):")


def _section_num(section: dict) -> str:
    import re

    sid = section.get("id", "")
    m = re.search(r"(\d+)", sid)
    if m:
        return m.group(1).zfill(2)
    return "00"


def _fallback_subtitle(section: dict) -> str:
    # Use the first sentence of narration — human-readable, no storyboard junk
    narration = section.get("narration", "")
    if narration:
        sentence = re.split(r"[.!?]", narration)[0].strip()
        if sentence:
            return sentence[:60] + ("..." if len(sentence) > 60 else "")
        words = narration.split()
        return " ".join(words[:8]) + ("..." if len(words) > 8 else "")
    return "Visual overview"


def _narration_bullets(section: dict) -> list[str]:
    """The narration as up to four bullet points, each wrapped to a few lines.

    One bullet per sentence. A longer narration keeps its first three
    sentences and its last one, which usually carries the conclusion.
    """
    narration = " ".join(str(section.get("narration", "")).split())
    if not narration:
        return [_fallback_subtitle(section)]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", narration) if s.strip()]
    width = _BULLET_WRAP_SHORT if paths.is_short() else _BULLET_WRAP
    bullets = []
    if len(sentences) > _MAX_BULLETS:
        sentences = sentences[: _MAX_BULLETS - 1] + sentences[-1:]
    for sentence in sentences:
        if len(sentence) > 3 * width:
            sentence = sentence[: 3 * width - 3].rsplit(" ", 1)[0] + "..."
        lines = textwrap.wrap(sentence, width) or [sentence]
        bullets.append("\u2022 " + "\n   ".join(lines))
    return bullets
