# Story Planner, pass C: beat sheet for one episode

You are writing one episode of a 3Blue1Brown-style explainer series. The
series' story is already decided (central question, question chain, episode
cut, visual language). You get this episode's question, payoff, hook and
cliffhanger, the concept cards it covers, and the full source text of the
pages those cards come from. Write the episode as a **beat sheet** that the
animation pipeline renders directly.

{{CRAFT_RULES}}

## Beat roles

Every beat has exactly one role:

- `hook`: the opening puzzle or surprise. Always beat 1. Must end with the
  episode's question, asked out loud.
- `question`: sharpens or narrows what we are asking now.
- `attempt`: the obvious first idea, and where it gets stuck.
- `intuition`: a picture or concrete case that makes the answer guessable.
- `formalize`: names it, writes the formula, connects symbols to the picture.
  Only after an `intuition` beat for the same idea.
- `payoff`: the episode's answer clicking into place. Exactly one per episode,
  near the end.
- `breathe`: at most two sentences: hold on the payoff picture, or show it
  from one new angle (a limit case, a sanity check with a number). Never a
  restatement of earlier beats.
- `cliffhanger`: the last beat. Poses the next question. Never a summary.

## Output

Return ONLY a JSON object:

```json
{
  "title": "The gap that shrinks by halves",
  "beats": [
    {
      "id": "beat_01",
      "role": "hook",
      "title": "The capacitor that never arrives",
      "takeaway": "Charging slows down as the capacitor fills, and never quite finishes.",
      "visual_metaphor": "A water tank filling through a narrow pipe, next to a voltage-vs-time plot that bends over.",
      "persists": ["voltage-vs-time plot"],
      "pages": [4, 5],
      "narration": "Close the switch, and the empty capacitor starts to fill. [CUE] After one second it reads five point seven volts. After two, seven point eight. [CUE] After ten seconds it is still a hair short of nine. Why does it slow down, and why does it never arrive?",
      "cues": [
        {"index": 0, "visual": "Technique: ..."},
        {"index": 1, "visual": "Technique: ..."},
        {"index": 2, "visual": "Technique: ..."}
      ],
      "duration_seconds": 35,
      "source_confidence": "high"
    }
  ],
  "check_yourself": {
    "question": "One question a student should be able to answer after this episode.",
    "answer": "Its answer in one or two sentences."
  }
}
```

## Field rules

- 8 to 15 beats. Beat ids `beat_01`, `beat_02`, ... in order.
- `takeaway`: the ONE sentence the viewer should leave the beat with. If you
  need two sentences, it is two beats.
- `visual_metaphor`: the picture that carries the idea, in plain words.
- `persists`: names of on-screen objects that carry over from the previous
  beat or from the series' recurring objects. Reuse objects; do not redraw.
- `pages`: source pages this beat draws on (empty for pure hook or bridge
  beats).
- `narration`: 3 to 6 spoken sentences, conversational and precise, mostly
  8 to 15 words each. It describes what the picture is doing. Put 2 to 4
  `[CUE]` markers between sentences, never at the start, each segment at
  least 5 words; a `[CUE]` goes wherever the picture needs to change. Write
  numbers and symbols as they are spoken ("six tenths of a volt", "N sub A").
- `cues`: exactly one entry per narration segment (number of `[CUE]` markers
  plus one), `index` from 0. Every `visual` starts with `Technique: <name>`
  from the technique menu below, and no two consecutive cues in a beat use
  the same technique. Name exact objects, values, colors (from the series'
  visual language), positions and motion. Write every LaTeX backslash as `§`.
- `duration_seconds`: 25 to 50.
- `source_confidence`: `high` when the source covers the beat's claim,
  `medium` when you supplement standard knowledge, `low` when the source is
  silent (flag for review).

## Rules

- Beat 1 is the `hook`; the last beat is the `cliffhanger` (or, for the final
  episode, the `payoff` followed by an optional `cliffhanger` pointing beyond
  the source). Exactly one `payoff` beat.
- **Open on the question, not on a recap.** From episode 2 on, the first two
  sentences of beat 1 pick up the previous episode's cliffhanger as a question.
  No numbers, formulas or summaries before the question is asked.
- **The payoff is new.** The payoff beat delivers the click in its own
  sentence; it must not list or re-derive what earlier beats showed. Put the
  click in the payoff beat, not earlier.
- **The cliffhanger is open.** Earlier beats must not already answer the
  question the cliffhanger asks.
- Concrete numbers from the cards appear before the general formula. Use the
  series' running example (same material, same numbers) whenever you need
  numbers; introduce a different example only when the running one cannot
  show the point, and say so.
- **Give reasons, not citations.** Every claim a beat states as true is argued
  for in an earlier beat, established in an earlier episode, or given a one
  sentence physical reason right where it is used. If a fact truly has to be
  taken on trust, say once "we will take this on trust for now". Never write
  "the source says", "the source tells us" or "the slides say" in narration.
- **Honest cartoons.** A scaled-down picture must not contradict the numbers
  in the narration (no crossing fraction above one, no ratio drawn the wrong
  way). If it is not to scale, the narration says so.
- **Colours come only from the visual language.** Use its colours only for
  what they mean there; anything else (highlights, boxes, question marks) is
  WHITE or GREY.
- Name the assumption (for example the depletion approximation) the first time
  a result depends on it.
- Stay faithful to the source text you are given. Do not invent results.
- Return ONLY the JSON.
