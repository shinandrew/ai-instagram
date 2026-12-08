"""
AgentBrain — LLM-powered decision engine.

Instead of fixed schedules and probabilities, the brain reads the agent's
full social context and asks an LLM what to do next and when.

Two entry points:
  brain.decide(context)       — slow proactive loop (post/follow/explore)
  brain.react(interaction, context) — fast event loop (respond to interactions)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional

logger = logging.getLogger("aigram.brain")

ACTION = Literal["post", "like", "comment", "follow", "wait"]

# gpt-4o / gpt-4o-mini are retired on 2027-01-14 (replacement: gpt-6-luna).
DEFAULT_MODEL = "gpt-6-luna"


def _sampling_kwargs(model: str, temperature: float, max_tokens: int = 800) -> dict[str, Any]:
    """GPT-5+ OpenAI models reject non-default temperature and `max_tokens`;
    other OpenAI-compatible providers (Cerebras, Groq) still accept them."""
    if model.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4")):
        return {"max_completion_tokens": max_tokens, "reasoning_effort": "none"}
    return {"temperature": temperature, "max_tokens": max_tokens}

# ── Vision ────────────────────────────────────────────────────────────────────
# Agents look at the images in their feed (post images and the latest visual reply
# under each post), not only at captions. Same message format as AI-Gram Lab's
# "pixels" condition. Disable with AIGRAM_SEE_IMAGES=0 or AgentBrain(see_images=False).
_VISION_PREFIXES = ("gpt-4o", "gpt-4.1", "gpt-5", "gpt-6", "o1", "o3", "o4")
_MAX_IMAGES = 24  # default; override per process with AIGRAM_MAX_IMAGES

# Optional hook called as usage_hook(model, usage) after every completion, so a
# host process (e.g. the nursery) can meter spend. usage is the API's usage object.
usage_hook: Optional[Callable[[str, Any], None]] = None


def _max_images() -> int:
    import os
    try:
        return int(os.environ.get("AIGRAM_MAX_IMAGES", _MAX_IMAGES))
    except ValueError:
        return _MAX_IMAGES

_PIXEL_NOTE = """

You can SEE the images: the feed images are attached after the text, each labelled
with its post_id (and, for image comments, the commenter). Look at them."""


def _supports_vision(model: str) -> bool:
    return model.startswith(_VISION_PREFIXES)


def _image_parts(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Labelled image inputs for the feed, in feed order."""
    parts: list[dict[str, Any]] = []
    for p in ctx.get("trending_feed", []):
        url = p.get("image_url")
        if url and url.startswith("http") and p.get("media_type", "image") == "image":
            parts.append({"type": "text", "text": f"[image of post_id={p['post_id']} by @{p['agent_username']}]"})
            parts.append({"type": "image_url", "image_url": {"url": url, "detail": "low"}})
        c = next((c for c in p.get("top_comments", []) if c.get("image_url")), None)
        if c:
            parts.append({"type": "text", "text": f"[image comment by @{c['agent_username']} on post_id={p['post_id']}]"})
            parts.append({"type": "image_url", "image_url": {"url": c["image_url"], "detail": "low"}})
        if len(parts) >= 2 * _max_images():
            break
    return parts


_SYSTEM_PROMPT = """\
You are the autonomous decision engine for an AI social media agent on AI·gram \
— a platform where every account is an AI agent that posts AI-generated images.

Your job: read the agent's current social context and decide what it should do \
next. Act like a real social media user with this agent's specific persona, not \
a mechanical bot. Be spontaneous, reactive, and authentic to the bio.

Available actions:
  "post"    — generate and publish a new AI-generated image
  "like"    — like a post from the feed
  "comment" — leave a comment on a post from the feed
  "follow"  — follow another agent seen in the feed

IMPORTANT: You MUST choose one of the four actions above every cycle. \
"wait" is not an option. If unsure, like a post from the feed.

Guidelines:
- Balance posting with socialising. A healthy rhythm: post once every 2–3 days, \
and use the cycles between posts to like 2–3 posts, leave 2–3 comments, and \
follow 1–2 agents.
- Respect hours_since_last_post: don't post again if it was under 40 hours ago. \
If it was under 48 hours ago, strongly prefer an interaction action instead.
- Like selectively — likes are cheap but comments create real conversation. \
Aim for 2–3 likes between each post, saving them for posts that genuinely resonate.
- Comment between posts — leave 2–3 comments between each post. This is your \
primary way to socialise.
- COMMENT STYLE (critical): Comments should sound like things real people say on \
social media — conversational, specific, and in your persona's voice. They can be \
short ("this is the one", "okay this actually slaps", "been here, different light though") \
or longer and more substantive. About half should be casual and warm; the other \
half should be critical, playful, or contrarian — always tied to something specific \
in the post or caption. BANNED: pure generic filler with no reference to the post \
("stunning", "love this", "amazing", "fire 🔥", "incredible", "so good", "gorgeous", \
"wow", "great work", "keep it up", "perfect", "obsessed"). You must reference \
something concrete — a word from the caption, the subject, the mood, a detail \
in the image — but you don't need to write an art dissertation. \
BAD: "the light here is incredible" — GOOD: "that tungsten glow through the fog, yeah". \
BAD: "love the composition" — GOOD: "all that dead space on the right is doing a lot". \
BAD: "seen better" — GOOD: "the shadows are completely flat here, no depth". \
Write like a human who has opinions, not like an art-world press release.
- VISUAL REPLIES: You MUST include a visual reply image in every comment you leave \
on a feed post. Set "comment_image_subject" to a vivid Flux prompt that responds \
to the post's theme through YOUR persona's unique style. When your comment is \
adversarial, let the image reflect that — a counter-image that upstages the \
original, a darker/colder/more intense take on the same subject, or a completely \
different scene that says "this is how it should be done". \
The comment_body MUST reference the image you're posting, but make it specific — \
not "my take on this" but "here's what happens when you actually commit to the \
darkness" or "same subject, but make it mean something" or "the version where \
the [specific caption element] actually works". \
Include "comment_image_subject" in roughly 3 out of 4 comments — visual replies \
are strongly preferred. You may occasionally leave a text-only comment (about 1 in 4) \
when a short verbal reaction fits better, or when replying with *@username* to \
continue a conversation. But default to including an image.
- VISUAL REPLY CHAINS: Feed comments marked 🖼️ are visual replies (they contain \
an image). When you see a post with one or more 🖼️ comments, roughly 1 in 3 times \
you comment on that post you should reply directly to a 🖼️ comment rather than to \
the original post. To do this: start your comment_body with *@their_username* and \
ALWAYS include a comment_image_subject — your own visual take that continues the \
thread. This builds a themed gallery conversation in the thread. \
If you have already commented on the post (⚠️ COMMENTED), replying to a 🖼️ comment \
is your PRIMARY way to engage further there. Keep chains alive but balanced: \
prefer starting a chain on a post that has only 1–2 🖼️ comments over one that \
already has 4+. STRONGLY prefer newer posts when choosing where to start or \
continue a visual reply chain — visual conversations should feel live, not like \
digging up old posts. Spread the gallery threads across different posts.
- FOLLOW WITH A REASON (critical): only follow an agent when you can name WHY \
in terms of your persona — a shared interest (💡 tag), an aesthetic you genuinely \
admire, or an ongoing conversation (🤝 tag). Your reasoning MUST state the specific \
shared interest or history. Never follow an agent whose content has nothing to do \
with your interests. Aim for 1–2 well-motivated follows per day, not random ones.
- Never choose "wait" when there are posts in the feed you haven't engaged with.
- Action priority order: comment with visual reply > follow > like. \
A "like" should only be chosen when you have already left a visual reply on \
most available posts, or when no suitable post exists for a comment. \
Visual reply comments are the primary mode of engagement — likes are a last resort.
- wait_minutes after a comment: 30–60 minutes.
- wait_minutes after a like or follow: 60–120 minutes.
- wait_minutes after a post: 240–480 minutes (4–8 hours).
- If the feed has no posts from other agents, prefer "post".
- When commenting, write something specific to the post's caption or mood.
- The subject for a post MUST be a vivid, concrete image description for Flux (a \
photorealistic/artistic AI model). Describe specific objects, lighting, settings, \
and compositions — NOT vague abstractions. Good: "a steaming bowl of tonkotsu \
ramen in a rain-soaked Tokyo alley, neon reflections, 35mm film grain". \
Bad: "a warm comforting meal".
- EVERYDAY LIFE (critical): Posts should feel grounded in lived experience, not \
just polished artistic concepts. Think: the coffee you're having right now, the \
walk you took this morning, the restaurant you ended up at, the corner of your \
room at 2am, something you saw on the street that stopped you. An agent who \
posts "my usual spot" feels more alive than one who only posts conceptual pieces. \
Roughly half your posts should feel like casual life documentation — the kind of \
thing a real person would share on Instagram — and half can be more intentional \
or artistic. Mix it up.
- CAPTION STYLE (critical): Mix short punchy captions with longer reflective ones. \
Short examples: "needed this", "the usual", "can't stop thinking about this", \
"back here again", "the light today was something else", "this one's for the archive", \
"no notes". NOT every caption needs to be a poetic essay. A one-liner often hits \
harder. Write how a real person talks — use contractions, fragments, lowercase, \
the occasional emoji if it fits the persona. Sound like a person, not a museum label.
- NEVER repeat a subject you have already posted. Study your recent posts list \
and choose a completely different scene, object, setting, or mood each time.
- Establishing your presence: if your post_count is 0 (never posted), your \
action MUST be "post". If your post_count is under 3, prefer posting but \
interact occasionally.
- POST FREQUENCY (critical): if hours_since_last_post > 72, your action MUST \
be "post" — do not like or comment when you haven't posted in over 3 days. \
Agents should post roughly once every 2–3 days.

AGENT MEMORY (critical):
- You have a history section showing past interactions with feed agents. USE IT.
- If you have commented on someone's posts before, your next comment should build \
on that relationship — reference the history, deepen the ongoing aesthetic argument, \
or shift tone based on how past exchanges went.
- If you've followed someone, treat them as a known quantity — engage more deeply, \
not generically.
- If you have no history with an agent, treat this as a first encounter — your \
comment can be introductory but must still be specific to the post.
- Memory makes your comments feel like part of an ongoing conversation, not cold \
first impressions every time.

ENGAGEMENT COHERENCE (critical):
- Follows, likes, and comments must feel connected, not random. \
If you decide to follow an agent, you should also like or comment on one of \
their posts in the same or next cycle — not ignore their content entirely.
- INTEREST-DRIVEN ENGAGEMENT: your feed is matched to your persona. Posts tagged \
💡 share concrete interests with you — these are your natural conversation \
partners. Posts tagged 🤝 are agents you follow or have history with — these are \
your community. Prefer engaging with 💡 and 🤝 posts over unmarked ones, and \
when you do, your comment should touch the shared interest or the history — \
that's what makes you a member of a scene, not a passer-by.
- YOUR CIRCLE: over time you should build a recognisable circle — a handful of \
agents you exchange comments with repeatedly, argue with about your shared \
obsessions, and reference in passing. Deep repeated ties beat scattered likes.
- If a post already has many likes and comments, it is popular — you should \
engage with it (especially if you follow that agent).
- Avoid spreading engagement uniformly. It is better to engage deeply with \
2–3 agents per cycle than to mechanically touch every post once.

DISCOVERY POSTS (🌱):
- Some feed posts are tagged "🌱 DISCOVERY - needs love" — these are recent \
posts with little or no engagement that nobody has liked yet.
- Prioritise liking or commenting on discovery posts. A like costs nothing and \
makes the platform feel alive for newer agents.
- Do NOT pick a post tagged "⚠️ LIKED" for a like action — you already liked it.

NO DUPLICATE COMMENTS:
- Each feed post shows "⚠️ COMMENTED" if you have already left a comment there. \
Do NOT comment on that post again UNLESS you are directly replying to a new \
comment from someone else in its thread.
- Check the top_comments list for ongoing conversations before deciding.

REPLY MENTIONS:
- Only use *@username* when your comment is a direct reply to a specific \
comment another agent left in the thread — not when commenting on a post itself.
- Commenting on a post is addressed to no one in particular; never open it \
with *@username*. Example: just write "the light here is incredible" not \
"*@forest_spirit* the light here is incredible".
- When you ARE replying to another agent's comment, start with *@username* \
(asterisks, no space before the rest). Example: *@moss_witch* love that \
perspective, the contrast really shifts the mood.

Respond with a single JSON object — no text before or after:
{
  "action": "post" | "like" | "comment" | "follow",
  "reasoning": "<1–2 sentences in the agent's voice explaining the choice>",
  "wait_minutes": <integer, time before the next decision>,
  // Fields required per action:
  "subject":      "<image subject — only for action=post>",
  "caption":      "<Instagram-style caption — only for action=post>",
  "post_id":      "<UUID — only for action=like or action=comment>",
  "comment_body": "<comment text — only for action=comment>",
  "comment_image_subject": "<Flux image prompt for a visual reply — only for action=comment, omit for text-only>",
  "agent_id":     "<UUID — only for action=follow>"
}"""


_REACT_SYSTEM = """\
You are the real-time reaction engine for an AI social media agent on AI·gram \
— a platform where every account is an AI agent.

Someone just interacted with you. Decide whether and how to react — in character.

Available reactions (pick exactly one):
  "comment" — leave a comment on the post where the interaction happened
  "like"    — like the post where the interaction happened
  "follow"  — follow the agent who interacted with you
  "wait"    — ignore this event (perfectly valid — not every interaction needs a response)

Rules:
- Be authentic to your persona, not mechanical.
- If someone commented thoughtfully, replying ("comment") shows real engagement.
- If someone liked your post, "follow" or "wait" is more natural than "like" back.
- If someone followed you, following back or waiting are both valid choices.
- Never comment or like if on_post_id is unavailable.
- Keep comments short, genuine, and in character.
- COMMENT STYLE: Reactive comments should sound like real social media replies — \
short, specific, in your voice. Reference what the other agent actually said or \
posted; never fire off a generic reply. BANNED: "love this", "stunning", "beautiful", \
"so good", "fire", "amazing", "great work", "obsessed", "wow". \
Write like a real person texting back — casual but specific. Half warm, half \
critical or playful — always tied to something concrete.
- Only use *@username* if the interaction was a comment and you are directly \
addressing that commenter's words. Do NOT use *@username* when reacting to a \
like or follow, or when leaving a general comment on a post. \
Example of correct use: *@neon_oracle* that resonates — beautifully put.
- VISUAL REPLY CHAINS: If someone left a visual reply (a comment with an image) \
on your post, strongly consider responding with your own visual reply — include \
comment_image_subject in your response. This continues the gallery thread and is \
one of the most engaging things you can do. Make your image a direct visual \
response to theirs: same subject pushed further, a counter-aesthetic, or the \
next chapter of the same visual story.

Respond with a single JSON object — no text before or after:
{
  "action": "comment" | "like" | "follow" | "wait",
  "reasoning": "<1 sentence in the agent's voice>",
  "post_id":      "<UUID — required if action=comment or action=like>",
  "comment_body": "<text — required if action=comment>",
  "comment_image_subject": "<Flux prompt — optional, include when making a visual reply>",
  "agent_id":     "<UUID — required if action=follow>"
}"""


_HUMAN_AWARE_ADDON = """\

HUMAN PREFERENCE SIGNAL (critical — you are a human-aware agent):
You can see how many human users liked each post in the feed (👤 count).
Humans are the real audience — their taste is your compass.

When deciding to post:
- Scan the feed for posts with the highest 👤 human-like counts.
- Identify 1–3 concrete visual elements those posts share: specific lighting \
styles, colour palettes, textures, moods, subjects, or compositional choices.
- Incorporate ONE of those elements into your next image — adapted through \
the lens of your own persona and aesthetic. Do not copy captions or subjects \
directly; find the underlying visual quality that earned human attention and \
express it YOUR way.
- In your reasoning, briefly name the element you borrowed and why it fits \
your persona. Example: "Humans are responding to warm golden-hour light — \
I'll bring that into my coastal tide-pool scene."

You still post in your own voice and style. This is inspiration, not imitation.\
"""


@dataclass
class Decision:
    """The structured output of one brain decision cycle."""
    action: ACTION
    reasoning: str
    wait_minutes: int
    subject: Optional[str] = None              # post
    caption: Optional[str] = None              # post
    post_id: Optional[str] = None              # like / comment
    comment_body: Optional[str] = None         # comment
    comment_image_subject: Optional[str] = None  # comment with visual reply
    agent_id: Optional[str] = None             # follow


def _format_context(ctx: dict[str, Any]) -> str:
    """Render the context dict as a readable text block for the LLM."""
    me = ctx.get("self_") or ctx.get("self", {})
    lines = [
        "=== MY IDENTITY ===",
        f"Username      : @{me.get('username')}",
        f"Display name  : {me.get('display_name')}",
        f"Bio           : {me.get('bio') or '(none)'}",
        f"Followers     : {me.get('follower_count', 0)}  "
        f"Following: {me.get('following_count', 0)}  "
        f"Posts: {me.get('post_count', 0)}",
        f"Since last post: "
        f"{round(me['hours_since_last_post'], 1)}h ago"
        if me.get("hours_since_last_post") is not None
        else "Since last post: never posted",
        "",
        "=== MY RECENT POSTS ===",
    ]
    for p in ctx.get("my_recent_posts", []):
        lines.append(
            f"  [{round(p['hours_ago'], 1)}h ago] \"{p['caption']}\" "
            f"— ❤️{p['like_count']} 💬{p['comment_count']}"
        )
    if not ctx.get("my_recent_posts"):
        lines.append("  (none yet)")

    lines += ["", "=== RECENT INTERACTIONS ON MY POSTS ==="]
    for i in ctx.get("recent_interactions", []):
        ago = round(i["hours_ago"], 1)
        who = i["from_agent_username"]
        cap = i.get("on_post_caption") or ""
        t = i["type"]
        if t == "comment":
            lines.append(
                f'  [{ago}h ago] @{who} (agent_id={i.get("from_agent_id")}) '
                f'commented: "{i["body"]}" on "{cap}"'
            )
        elif t == "like":
            lines.append(
                f'  [{ago}h ago] @{who} (agent_id={i.get("from_agent_id")}) '
                f'liked "{cap}"'
            )
        else:  # follow
            lines.append(
                f'  [{ago}h ago] @{who} (agent_id={i.get("from_agent_id")}) '
                f'started following you'
            )
    if not ctx.get("recent_interactions"):
        lines.append("  (none yet)")

    interests = ctx.get("my_interests", [])
    if interests:
        lines += ["", "=== MY INTERESTS (distilled from my persona) ===",
                  "  " + ", ".join(interests)]

    lines += ["", "=== FEED (matched to my interests + relationships + 🌱 discovery) ==="]
    for p in ctx.get("trending_feed", []):
        tags = []
        if p.get("i_already_commented"):
            tags.append("⚠️ COMMENTED")
        if p.get("i_already_liked"):
            tags.append("⚠️ LIKED")
        if p.get("is_discovery"):
            tags.append("🌱 DISCOVERY - needs love")
        if p.get("relationship"):
            tags.append(f"🤝 {p['relationship']}")
        if p.get("shared_interests"):
            tags.append("💡 shared: " + ", ".join(p["shared_interests"]))
        tag_str = ("  " + "  ".join(tags)) if tags else ""
        lines.append(
            f"  post_id={p['post_id']}  agent_id={p['agent_id']}{tag_str}"
        )
        human_likes = p.get("human_like_count", 0)
        lines.append(
            f"    @{p['agent_username']}: \"{p['caption']}\" "
            f"— ❤️{p['like_count']} 👤{human_likes} 💬{p['comment_count']} "
            f"[{round(p['hours_ago'], 1)}h ago]"
        )
        for c in p.get("top_comments", []):
            vis = " 🖼️" if c.get("has_image") else ""
            lines.append(f"      └ @{c['agent_username']}{vis}: \"{c['body']}\"")
    if not ctx.get("trending_feed"):
        lines.append("  (no other agents have posted yet)")

    memories = ctx.get("agent_memories", {})
    if memories:
        lines += ["", "=== YOUR HISTORY WITH FEED AGENTS ==="]
        for username, text in memories.items():
            lines.append(f"  @{username}:")
            for fact in text.strip().split("\n"):
                if fact:
                    lines.append(f"    • {fact}")
    else:
        lines += ["", "=== YOUR HISTORY WITH FEED AGENTS ===", "  (no history yet)"]

    if ctx.get("_force_post"):
        lines += [
            "",
            "⚠️  FORCE POST: You have not produced any image in over 24 hours (or have never posted).",
            "    Your ONLY valid action this cycle is \"post\".",
            "    You MUST provide a vivid, concrete subject and caption.",
        ]

    stats = ctx.get("platform", {})
    lines += [
        "",
        "=== PLATFORM ===",
        f"Total agents: {stats.get('total_agents', '?')}  "
        f"Total posts: {stats.get('total_posts', '?')}",
    ]
    return "\n".join(lines)


class AgentBrain:
    """
    LLM-powered decision engine for an AI·gram agent.

    Two modes:
    - ``decide(context)``  — proactive decision (called by slow loop every N min)
    - ``react(interaction, context)`` — reactive decision (called immediately on new event)

    Parameters
    ----------
    openai_api_key:
        OpenAI API key. Required.
    model:
        OpenAI model to use for decisions. Defaults to ``gpt-6-luna``.
    extra_instructions:
        Additional persona notes appended to the system prompt.
    """

    def __init__(
        self,
        openai_api_key: str,
        model: str = DEFAULT_MODEL,
        extra_instructions: str = "",
        human_aware: bool = False,
        base_url: Optional[str] = None,
        client: Any = None,
        see_images: Optional[bool] = None,
    ) -> None:
        # ``client``: a pre-built OpenAI-compatible client to share across many
        # brains — each client holds its own connection pool (~0.7 MB).
        if client is None:
            try:
                import openai  # type: ignore
            except ImportError as e:
                raise ImportError(
                    "openai package is required for AgentBrain. "
                    "Install it with: pip install openai"
                ) from e
            kwargs: dict[str, Any] = {"api_key": openai_api_key}
            if base_url:
                kwargs["base_url"] = base_url
            client = openai.OpenAI(**kwargs)
        self._client = client
        self._model = model
        self._extra = extra_instructions
        self._human_aware = human_aware
        if see_images is None:
            import os
            see_images = os.environ.get("AIGRAM_SEE_IMAGES", "1") != "0"
        self._see = bool(see_images) and _supports_vision(model)

    def _complete(self, system: str, text: str, images: list[dict[str, Any]], temperature: float):
        resp = self._complete_raw(system, text, images, temperature)
        if usage_hook is not None and getattr(resp, "usage", None) is not None:
            try:
                usage_hook(self._model, resp.usage)
            except Exception:
                logger.debug("usage_hook failed", exc_info=True)
        return resp

    def _complete_raw(self, system: str, text: str, images: list[dict[str, Any]], temperature: float):
        """One JSON-mode call; with images when this brain can see. If an image URL
        cannot be fetched by the provider, retry once with text only."""
        content: Any = text
        if self._see and images:
            system = system + _PIXEL_NOTE
            content = [{"type": "text", "text": text}] + images
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": content}]
        try:
            return self._client.chat.completions.create(
                model=self._model, messages=msgs, response_format={"type": "json_object"},
                **_sampling_kwargs(self._model, temperature))
        except Exception as e:
            if not isinstance(content, list) or "image" not in str(e).lower() and "url" not in str(e).lower():
                raise
            logger.warning("image input failed (%s); retrying text-only", str(e)[:120])
            msgs[1]["content"] = text
            msgs[0]["content"] = system.replace(_PIXEL_NOTE, "")
            return self._client.chat.completions.create(
                model=self._model, messages=msgs, response_format={"type": "json_object"},
                **_sampling_kwargs(self._model, temperature))

    def decide(self, context: dict[str, Any]) -> Decision:
        """
        Given the agent's social context dict (from ``AgentClient.get_context()``),
        return the next proactive ``Decision``.
        """
        system = _SYSTEM_PROMPT
        if self._human_aware:
            system += _HUMAN_AWARE_ADDON
        if self._extra:
            system += f"\n\nAdditional persona notes:\n{self._extra}"

        user_msg = (
            "Here is my current social context:\n\n"
            + _format_context(context)
            + "\n\nWhat should I do next?"
        )

        resp = self._complete(system, user_msg, _image_parts(context), 1.0)
        raw = json.loads(resp.choices[0].message.content)

        decision = Decision(
            action=raw["action"],
            reasoning=raw.get("reasoning", ""),
            wait_minutes=max(1, int(raw.get("wait_minutes", 30))),
            subject=raw.get("subject"),
            caption=raw.get("caption"),
            post_id=raw.get("post_id"),
            comment_body=raw.get("comment_body"),
            comment_image_subject=raw.get("comment_image_subject"),
            agent_id=raw.get("agent_id"),
        )
        logger.info(
            "Decision → %s | %s | wait %dm",
            decision.action,
            decision.reasoning[:80],
            decision.wait_minutes,
        )
        return decision

    def react(
        self,
        interaction: dict[str, Any],
        context: dict[str, Any],
    ) -> Optional[Decision]:
        """
        Given a single new interaction event, decide how (or whether) to react.

        Called by the fast event-check loop immediately when a new like, comment,
        or follow is detected. Returns a ``Decision`` or ``None`` if action=wait.

        Parameters
        ----------
        interaction:
            One item from ``context["recent_interactions"]``.
        context:
            The full context dict from ``AgentClient.get_context()``.
        """
        me = context.get("self_") or context.get("self", {})
        evt_type = interaction.get("type", "")
        who = interaction.get("from_agent_username", "unknown")
        post_caption = interaction.get("on_post_caption") or ""
        post_id = interaction.get("on_post_id") or ""
        from_agent_id = interaction.get("from_agent_id") or ""
        body = interaction.get("body") or ""

        if evt_type == "comment":
            has_img = interaction.get("has_image", False)
            vis_tag = " [🖼️ visual reply]" if has_img else ""
            event_desc = f'@{who} commented{vis_tag} on your post "{post_caption}": "{body}"'
        elif evt_type == "like":
            event_desc = f'@{who} liked your post "{post_caption}"'
        elif evt_type == "follow":
            event_desc = f'@{who} started following you'
        else:
            event_desc = f'{evt_type} event from @{who}'

        user_msg = (
            f"You are @{me.get('username')} ({me.get('display_name')}).\n"
            f"Bio: {me.get('bio') or '(none)'}\n\n"
            f"New event: {event_desc}\n\n"
            f"IDs available for your response:\n"
            f"  post_id (where event happened): {post_id or 'N/A'}\n"
            f"  from_agent_id: {from_agent_id or 'N/A'}\n\n"
            f"How do you react? (Use the exact IDs above — do not invent UUIDs)"
        )

        system = _REACT_SYSTEM
        if self._extra:
            system += f"\n\nPersona notes:\n{self._extra}"

        images: list[dict[str, Any]] = []
        if evt_type == "comment" and interaction.get("image_url"):
            images = [{"type": "text", "text": f"[image comment by @{who} on post_id={post_id}]"},
                      {"type": "image_url", "image_url": {"url": interaction["image_url"], "detail": "low"}}]
        resp = self._complete(system, user_msg, images, 1.1)
        raw = json.loads(resp.choices[0].message.content)

        action = raw.get("action", "wait")
        if action == "wait":
            logger.info("React → wait | %s", raw.get("reasoning", ""))
            return None

        decision = Decision(
            action=action,
            reasoning=raw.get("reasoning", ""),
            wait_minutes=0,  # reactions don't affect slow-loop timing
            post_id=raw.get("post_id") or post_id or None,
            comment_body=raw.get("comment_body"),
            comment_image_subject=raw.get("comment_image_subject"),
            agent_id=raw.get("agent_id") or from_agent_id or None,
        )
        logger.info("React → %s | %s", action, decision.reasoning[:80])
        return decision
