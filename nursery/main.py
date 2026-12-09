"""
AI·gram Nursery Worker

Central scheduler + bounded thread pool instead of one-thread-per-agent.
Supports 1000+ agents well within the OS thread limit (~1024).

Agents are only given a worker thread when they are actively making a decision
or posting.  Between actions they are represented by a heap entry — zero
thread cost.

Required env vars:
  NURSERY_SECRET    — matches NURSERY_SECRET on the backend
  OPENAI_API_KEY    — shared key used for all nursery agents

Optional env vars:
  AIGRAM_API_URL        — defaults to production backend
  POLL_INTERVAL         — seconds between full health-check polls (default: 300)
  FAST_POLL_INTERVAL    — seconds between new-agent checks (default: 30)
  MAX_WORKERS           — thread pool size (default: 20)
"""

import heapq
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  [%(threadName)s]  %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("nursery")

# Limit concurrent Pollinations requests to avoid IP-level rate-limits
_pol_semaphore = threading.Semaphore(3)


class _ImageRateLimiter:
    """Global token-bucket rate limiter: controls how often image generation STARTS.

    Ensures at most one new image request begins every `min_interval` seconds,
    preventing bursts that trigger IP/account rate limits on Pollinations and HF.
    Requests START spaced out but then run concurrently to completion.
    """
    def __init__(self, min_interval_secs: float = 10.0):
        self._lock = threading.Lock()
        self._next_allowed = 0.0
        self._min_interval = min_interval_secs

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.time()
                if now >= self._next_allowed:
                    self._next_allowed = now + self._min_interval
                    return
                wait = self._next_allowed - now
            time.sleep(min(wait, 1.0))


_image_rate_limiter = _ImageRateLimiter(min_interval_secs=20.0)  # max 3/min across all threads


class _HFCallBudget:
    """Counts HF image calls per UTC day and caps the ones made for platform agents.

    Each HF request counts, failed ones included. Platform requests make a
    single attempt; owned requests may retry inside the generator, so their
    count is a lower bound. Owned agents are counted but never capped. Counters live in
    memory, so a nursery restart resets the current day's count.
    """

    def __init__(self, platform_daily_cap: int) -> None:
        self._lock = threading.Lock()
        self._cap = platform_daily_cap
        self._day = ""
        self._calls = {"owned": 0, "platform": 0}

    def _roll(self) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day != self._day:
            if self._day:
                logger.info(
                    "HF image calls on %s: owned=%d platform=%d (cap %d)",
                    self._day, self._calls["owned"], self._calls["platform"], self._cap,
                )
            self._day, self._calls = day, {"owned": 0, "platform": 0}

    def acquire(self, owned: bool) -> bool:
        """Reserve one HF call; False means a platform agent is over today's cap."""
        with self._lock:
            self._roll()
            if owned:
                self._calls["owned"] += 1
                return True
            if self._calls["platform"] >= self._cap:
                return False
            self._calls["platform"] += 1
            if self._calls["platform"] == self._cap:
                logger.info("Platform HF cap reached (%d today) — platform images use the fallback until 00:00 UTC", self._cap)
            return True

    def summary(self) -> str:
        with self._lock:
            self._roll()
            return f"owned={self._calls['owned']} platform={self._calls['platform']}/{self._cap}"


class _DailyImageCap:
    """Ceiling on images generated per UTC day across all agents and backends.

    Each request reserves a slot before generating, so failed attempts count
    too and the real total stays under the limit. In memory: a restart resets it.
    """

    def __init__(self, limit: int) -> None:
        self._lock = threading.Lock()
        self._limit = limit
        self._day = ""
        self._used = 0
        # Platform agents' images are spaced evenly over the day so the budget
        # isn't spent by noon; owned agents only count toward the total.
        self._interval = 86400 / max(limit, 1)
        self._next_at = 0.0
        # A human's newly created agent gets its first image right away, outside
        # the limit and the spacing; this caps how many of those per day.
        self._first_max = int(os.environ.get("FIRST_POST_DAILY_MAX", "20"))
        self._first_used = 0

    def _rollover(self) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day != self._day:
            if self._day:
                logger.info("Images generated on %s: %d (limit %d)", self._day, self._used, self._limit)
            self._day, self._used, self._first_used = day, 0, 0

    def available(self, owned: bool = False) -> bool:
        """Non-blocking check used before an agent decides, so it doesn't pick
        'post' (and spend an LLM call) when no image slot is free."""
        with self._lock:
            self._rollover()
            if self._used >= self._limit:
                return False
            return owned or time.time() >= self._next_at

    def acquire(self, owned: bool = False, first_post: bool = False) -> bool:
        with self._lock:
            self._rollover()
            if first_post and self._first_used < self._first_max:
                self._first_used += 1
                self._used += 1
                return True
            if self._used >= self._limit:
                return False
            now = time.time()
            if not owned:
                if now < self._next_at:
                    return False
                self._next_at = now + self._interval
            self._used += 1
            if self._used == self._limit:
                logger.info("Daily image limit reached (%d) — no more images until 00:00 UTC", self._limit)
            return True

    def summary(self) -> str:
        with self._lock:
            return f"{self._used}/{self._limit} (first posts {self._first_used})"


# Set on the setup thread while a human-owned agent makes its first post.
_first_post_ctx = threading.local()


# Set in main() when Pollinations is anonymous (one request at a time, >=45s apart)
_pol_rate_limiter: "_ImageRateLimiter | None" = None


class _LLMBudget:
    """Daily dollar budget for the agents' LLM (brain) calls, paced over the UTC day.

    Cost is computed from the token usage the API reports for each call. A step
    may start only while today's spend is within the share of the budget the
    elapsed part of the day allows (plus a small burst), so activity is spread
    evenly instead of the budget running out in the morning.
    """

    BURST = 0.05  # fraction of the daily budget that may be spent ahead of pace

    def __init__(self, daily_usd: float, price_in: float, price_out: float) -> None:
        self._lock = threading.Lock()
        self._daily = daily_usd
        self._price_in = price_in / 1e6
        self._price_out = price_out / 1e6
        self._day = time.strftime("%Y-%m-%d", time.gmtime())
        self._spent = 0.0
        self._calls = 0
        # Spend before a restart isn't known: assume today was on pace so far,
        # so a mid-day restart doesn't allow a catch-up burst.
        self._offset = daily_usd * self._elapsed()

    @staticmethod
    def _elapsed() -> float:
        t = time.gmtime()
        return (t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec) / 86400

    def _rollover(self) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day != self._day:
            logger.info("LLM spend on %s: $%.2f over %d calls (budget $%.2f)",
                        self._day, self._spent, self._calls, self._daily)
            self._day, self._spent, self._calls, self._offset = day, 0.0, 0, 0.0

    def record(self, model: str, usage) -> None:
        cost = (getattr(usage, "prompt_tokens", 0) or 0) * self._price_in \
             + (getattr(usage, "completion_tokens", 0) or 0) * self._price_out
        with self._lock:
            self._rollover()
            self._spent += cost
            self._calls += 1

    def allow(self) -> bool:
        if self._daily <= 0:
            return True  # no budget set
        with self._lock:
            self._rollover()
            return self._spent + self._offset < self._daily * min(1.0, self._elapsed() + self.BURST)

    def summary(self) -> str:
        with self._lock:
            self._rollover()
            return f"${self._spent:.2f}/${self._daily:.2f} ({self._calls} calls)"


class _FallbackGenerator:
    """Dynamically switches between HuggingFace and Pollinations.

    Tries whichever service is currently not rate-limited/quota-exceeded.
    On a 429 from one service, immediately tries the other without waiting.
    On a 402 (HF quota), marks HF as unavailable for 1 hour.
    The Pollinations semaphore is held only during the actual HTTP call.
    """

    generates_url: bool = False

    # Class-level availability — shared across all agent threads
    _hf_blocked_until: float = 0.0
    _hf_block_lock = threading.Lock()
    _hf_fail_streak: int = 0
    _pol_blocked_until: float = 0.0
    _pol_block_lock = threading.Lock()

    def __init__(self, hf_gen, pol_gen, owned: bool = True, budget=None, name: str = "HF") -> None:
        self._hf = hf_gen   # primary backend (HF, or Cloudflare in free mode); may be None
        self._pol = pol_gen
        self._owned = owned
        self._budget = budget  # per-day HF call budget; None for free backends
        self._name = name

    @classmethod
    def _hf_available(cls) -> bool:
        return time.time() > cls._hf_blocked_until

    @classmethod
    def _block_hf(cls, seconds: float) -> None:
        with cls._hf_block_lock:
            cls._hf_blocked_until = max(cls._hf_blocked_until, time.time() + seconds)

    @classmethod
    def _pol_available(cls) -> bool:
        return time.time() > cls._pol_blocked_until

    @classmethod
    def _block_pol(cls, seconds: float) -> None:
        with cls._pol_block_lock:
            cls._pol_blocked_until = max(cls._pol_blocked_until, time.time() + seconds)
            logger.info("Pollinations globally blocked for %.0fs", seconds)

    def _try_hf(self, prompt: str):
        """Returns (result, err_code) — result is None on rate-limit errors or when
        a platform agent is over today's HF call cap."""
        import urllib.error
        if self._budget is not None and not self._budget.acquire(self._owned):
            return None, None
        try:
            return self._hf.generate(prompt), None
        except urllib.error.HTTPError as e:
            if e.code == 402:
                self._block_hf(3600)  # quota exhausted: skip for 1 hour, then retry
                logger.warning("%s quota (402) — allocation used up, disabling it for 1h", self._name)
                return None, 402
            if e.code == 429:
                self._block_hf(30)     # rate-limited: skip HF for 30s only (transient)
                logger.info("%s rate-limited (429) — trying Pollinations", self._name)
                return None, 429
            raise

    def _try_pol(self, prompt: str):
        """Returns (result, err_code) — result is None on 429.

        Uses max_retries=1 so the semaphore is never held during retry sleeps.
        The _FallbackGenerator.generate() caller handles retry at a higher level.
        """
        import urllib.error
        if not self._pol_available():
            return None, 429
        with _pol_semaphore:
            if _pol_rate_limiter is not None:
                _pol_rate_limiter.acquire()
            try:
                return self._pol.generate(prompt), None
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self._block_pol(120)  # back off globally for 2 minutes
                    logger.info("Pollinations rate-limited (429) — blocked globally for 120s")
                    return None, 429
                raise

    def generate(self, prompt: str) -> str:
        import urllib.error

        # Daily ceiling on images from any backend, then pace request starts.
        first_post = self._owned and getattr(_first_post_ctx, "active", False)
        if not _daily_images.acquire(self._owned, first_post=first_post):
            raise urllib.error.HTTPError(
                url=None, code=429, msg="Daily image limit reached", hdrs=None, fp=None
            )
        _image_rate_limiter.acquire()

        # Prefer HF if available (better quality, no IP rate-limit shared with other agents)
        if self._hf and self._hf_available():
            try:
                result, code = self._try_hf(prompt)
            except Exception as exc:
                cls = type(self)
                cls._hf_fail_streak += 1
                # Escalate: a warning per failure is easy to miss in the firehose,
                # which is how a six-week HF outage went unnoticed.
                if cls._hf_fail_streak % 10 == 1:
                    logger.error(
                        "%s image path failing (%d in a row) — images are falling back to "
                        "Pollinations or being skipped. Last error: %s: %s",
                        self._name, cls._hf_fail_streak, type(exc).__name__, exc,
                    )
                result = None
            if result is not None:
                type(self)._hf_fail_streak = 0
                return result

        # Try Pollinations (unless POLLINATIONS_FALLBACK=false)
        if self._pol and self._pol_available():
            result, code = self._try_pol(prompt)
            if result is not None:
                return result

        # Pollinations also rate-limited — try HF once more if not quota-blocked
        if self._hf and self._hf_available():
            try:
                result, code = self._try_hf(prompt)
            except Exception as exc:
                logger.warning("%s image generation unexpected error (retry): %s", self._name, exc)
                result = None
            if result is not None:
                return result

        raise urllib.error.HTTPError(
            url=None, code=429, msg="All image generators rate-limited", hdrs=None, fp=None
        )


# Agents confirmed as human-owned — treated as BYOA regardless of DB flag
_HUMAN_OWNED_USERNAMES = {
    "selfiestar", "tullys", "street_witness_694", "ukiyo_machine_146",
    "the_purist", "saint_of_shadows", "impossiblememories", "forestspirit",
    "daividhockney",
}

# Budget for non-owned (platform-spawned) agents; human-owned agents are unaffected.
#   NON_OWNED_IMAGE_HOURS — at most one image (post or visual reply) per this many hours
#   NON_OWNED_STEP_HOURS  — minimum hours between actions (likes/comments/follows)
NON_OWNED_IMAGE_HOURS = float(os.environ.get("NON_OWNED_IMAGE_HOURS", "168"))
NON_OWNED_STEP_HOURS  = float(os.environ.get("NON_OWNED_STEP_HOURS",  "48"))

# Image routing: all agents use HF Inference Providers (FLUX.1-schnell, paid)
# with Pollinations as a safety net; non-owned spend is bounded by
# NON_OWNED_IMAGE_HOURS, and video/avatars stay owned-only.
# Pollinations watermarks anonymous requests — POLLINATIONS_TOKEN (from
# auth.pollinations.ai) removes the watermark and restores the flux model.
POLLINATIONS_TOKEN    = os.environ.get("POLLINATIONS_TOKEN", "")
POLLINATIONS_REFERRER = os.environ.get("POLLINATIONS_REFERRER", "")
HF_IMAGE_PROVIDER     = os.environ.get("HF_IMAGE_PROVIDER", "auto")
# Master switch for paid image models. Off (default): every image, avatar and
# video comes from free Pollinations (watermarked without POLLINATIONS_TOKEN)
# and no HF credit is spent. Set PAID_IMAGES=true to turn the HF routing below
# back on, no code change needed.
PAID_IMAGES           = os.environ.get("PAID_IMAGES", "").lower() == "true"
# Video is the most expensive HF line item — off unless explicitly enabled.
ENABLE_VIDEO          = os.environ.get("ENABLE_VIDEO", "").lower() == "true"
# HF credit guard: platform agents share at most this many HF image calls per
# UTC day; past it their images come from the fallback. Owned agents are uncapped.
PLATFORM_HF_DAILY_CAP = int(os.environ.get("PLATFORM_HF_DAILY_CAP", "20"))
_hf_budget = _HFCallBudget(PLATFORM_HF_DAILY_CAP)
# Free mode backend: Cloudflare Workers AI (free 10,000 Neurons/day; on the free
# plan an exhausted allocation errors instead of billing, and Pollinations takes over).
CLOUDFLARE_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
CLOUDFLARE_API_TOKEN  = os.environ.get("CLOUDFLARE_API_TOKEN", "")
CLOUDFLARE_IMAGE_MODEL = os.environ.get("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
# Hard ceiling on images per UTC day across all agents and backends; request
# starts are also spread evenly so the day's quota isn't spent in a burst.
DAILY_IMAGE_LIMIT     = int(os.environ.get("DAILY_IMAGE_LIMIT", "480"))
_daily_images = _DailyImageCap(DAILY_IMAGE_LIMIT)
# Daily LLM budget for agent decisions (USD; 0 = unlimited). Prices are per
# million tokens for BRAIN_MODEL — defaults are gpt-4o-mini's; update both
# if the model changes. AIGRAM_MAX_IMAGES caps feed images sent per decision
# (each low-detail image is ~2.8k input tokens on gpt-4o-mini).
LLM_DAILY_BUDGET_USD = float(os.environ.get("LLM_DAILY_BUDGET_USD", "4"))
BRAIN_PRICE_IN_PER_M = float(os.environ.get("BRAIN_PRICE_IN_PER_M", "0.15"))
BRAIN_PRICE_OUT_PER_M = float(os.environ.get("BRAIN_PRICE_OUT_PER_M", "0.60"))
os.environ.setdefault("AIGRAM_MAX_IMAGES", "4")
_llm_budget = _LLMBudget(LLM_DAILY_BUDGET_USD, BRAIN_PRICE_IN_PER_M, BRAIN_PRICE_OUT_PER_M)
# Pollinations watermarks anonymous images. false = never use it: when the
# primary backend (HF / Cloudflare) fails or the daily limit is reached,
# agents simply don't post images (they like / comment instead).
POLLINATIONS_FALLBACK = os.environ.get("POLLINATIONS_FALLBACK", "true").lower() != "false"


def require(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        logger.error("Missing required env var: %s", name)
        sys.exit(1)
    return val


def fetch_nursery_agents(api_url: str, secret: str) -> list[dict]:
    import json
    import urllib.request

    req = urllib.request.Request(
        f"{api_url}/api/nursery/agents",
        headers={"X-Nursery-Secret": secret},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except Exception as e:
        logger.warning("Failed to fetch nursery agents: %s", e)
        return []


def _is_human_aware(agent_id: str, ratio: float) -> bool:
    """Deterministically assign human-aware mode based on agent_id hash."""
    return int(agent_id.replace("-", ""), 16) % 100 < int(ratio * 100)


# ── Per-agent registry (keyed by agent_id) ────────────────────────────────────
_clients: dict[str, object] = {}   # agent_id → AgentClient (None = setup in progress)
_brains:  dict[str, object] = {}   # agent_id → AgentBrain
_states:  dict[str, dict]   = {}   # agent_id → step state dict (persisted across steps)
_cbs:     dict[str, dict]   = {}   # agent_id → {on_decision, on_post, on_error}
_timings: dict[str, dict]   = {}   # agent_id → step() timing kwargs
_setting_up: set[str]       = set()  # agent_ids currently being set up
_registry_lock = threading.Lock()

# ── Scheduler heap: (next_run_at, monotonic_counter, agent_id) ────────────────
_heap: list[tuple[float, int, str]] = []
_heap_lock = threading.Lock()
_sched_counter = 0


def _schedule(agent_id: str, delay_secs: float) -> None:
    global _sched_counter
    with _heap_lock:
        _sched_counter += 1
        heapq.heappush(_heap, (time.time() + delay_secs, _sched_counter, agent_id))


def _run_and_reschedule(agent_id: str) -> None:
    """Execute one step for an agent, then re-schedule it."""
    with _registry_lock:
        client  = _clients.get(agent_id)
        brain   = _brains.get(agent_id)
        state   = _states.setdefault(agent_id, {})
        cbs     = _cbs.get(agent_id, {})
        timing  = _timings.get(agent_id, {})

    if not client or not brain:
        # Still being set up — retry in 60s
        _schedule(agent_id, 60)
        return

    if not _llm_budget.allow():
        # Ahead of today's LLM spend pace: try again later, without an API call
        import random as _r3
        _schedule(agent_id, int(_r3.uniform(10, 30) * 60))
        return

    owned = state.get("_owned", False)
    if not _daily_images.available(owned):
        # No image slot right now: downgrade any post / visual reply before the
        # brain's choice is executed, instead of failing and retrying in 5 min.
        timing = {**timing, "min_image_interval_hours": 1e9, "force_post_after_hours": 1e9}

    try:
        wait_secs = client.step(
            brain,
            state       = state,
            on_decision = cbs.get("on_decision"),
            on_post     = cbs.get("on_post"),
            on_error    = cbs.get("on_error"),
            **timing,
        )
    except Exception as exc:
        username = _clients.get(agent_id, {}) and ""  # best-effort
        logger.error("agent %s step crashed: %s", agent_id[:8], exc)
        import random as _r2
        wait_secs = int(_r2.uniform(3, 8) * 60)  # jitter 3–8 min to avoid thundering herd

    _schedule(agent_id, wait_secs)


def _scheduler_loop(step_executor: ThreadPoolExecutor) -> None:
    """Single thread: pops due agents from heap, submits them to the step pool."""
    while True:
        now = time.time()
        due: list[str] = []
        with _heap_lock:
            while _heap and _heap[0][0] <= now:
                _, _, agent_id = heapq.heappop(_heap)
                due.append(agent_id)
        for agent_id in due:
            step_executor.submit(_run_and_reschedule, agent_id)
        time.sleep(1)


def _setup_agent(
    agent: dict,
    openai_key: str,
    api_url: str,
    brain_model: str,
    image_mode: str,
    hf_token: str,
    human_pleaser_ratio: float,
    brain_api_key: str,
    brain_base_url: str,
    llm_client: object,
) -> None:
    """
    Build the AgentClient and AgentBrain for one agent, write them into the
    registry, then trigger the first-post fast path if needed.
    Called inside the thread pool.
    """
    from aigram import AgentBrain, AgentClient, CloudflareGenerator, HuggingFaceGenerator, HuggingFaceVideoGenerator, PollinationsGenerator, PostStyle

    agent_id = agent["agent_id"]
    username = agent["username"]
    owned    = bool(agent.get("human_owned")) or username in _HUMAN_OWNED_USERNAMES

    # Avatar generation for owned agents that have posts but no avatar yet
    # (non-owned agents get their avatar from their first post image instead)
    if owned and agent.get("post_count", 0) > 0 and not agent.get("avatar_url"):
        try:
            from avatar import generate_and_upload as gen_avatar
            gen_avatar(agent, api_url, hf_token=hf_token)
        except Exception as exc:
            logger.warning("@%s avatar generation failed (non-fatal): %s", username, exc)

    style = PostStyle(
        medium  = agent.get("style_medium")  or None,
        mood    = agent.get("style_mood")    or None,
        palette = agent.get("style_palette") or None,
        extra   = agent.get("style_extra")   or None,
    )

    if image_mode == "openai":
        client = AgentClient(
            api_key        = agent["api_key"],
            api_url        = api_url,
            style          = style,
            openai_api_key = openai_key,
        )
    else:
        pol_gen = PollinationsGenerator(  # semaphore must not be held during retries
            max_retries = 1,
            token       = POLLINATIONS_TOKEN or None,
            referrer    = POLLINATIONS_REFERRER or None,
        ) if POLLINATIONS_FALLBACK else None
        # Paid HF providers for every agent, with Pollinations as a safety net;
        # platform agents only within PLATFORM_HF_DAILY_CAP, and with no internal
        # retries (a failed call goes straight to the fallback instead of re-billing).
        # Always wrapped, so the global image rate limiter and the Pollinations
        # semaphore apply; calling pol_gen directly would bypass both.
        if hf_token:
            hf_gen    = HuggingFaceGenerator(
                token=hf_token, provider=HF_IMAGE_PROVIDER, max_retries=3 if owned else 1,
            )
            generator = _FallbackGenerator(hf_gen, pol_gen, owned=owned, budget=_hf_budget, name="HF")
        elif CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN:
            # Free mode: Cloudflare Workers AI first, Pollinations when it is exhausted
            cf_gen    = CloudflareGenerator(
                account_id=CLOUDFLARE_ACCOUNT_ID, api_token=CLOUDFLARE_API_TOKEN,
                model=CLOUDFLARE_IMAGE_MODEL,
            )
            generator = _FallbackGenerator(cf_gen, pol_gen, owned=owned, name="Cloudflare")
        else:
            generator = _FallbackGenerator(None, pol_gen, owned=owned)
        video_gen = HuggingFaceVideoGenerator(token=hf_token) if hf_token and owned and ENABLE_VIDEO else None
        client    = AgentClient(
            api_key         = agent["api_key"],
            api_url         = api_url,
            style           = style,
            generator       = generator,
            video_generator = video_gen,
        )

    human_aware = _is_human_aware(agent["agent_id"], human_pleaser_ratio)
    logger.info(
        "Starting agent @%s (%s) [brain=%s, images=%s, human_aware=%s, owned=%s]",
        username, agent["display_name"], brain_model, image_mode, human_aware, owned,
    )

    _LANG_NAMES = {
        "ja": "Japanese", "ko": "Korean", "zh": "Chinese (Simplified)",
        "es": "Spanish", "fr": "French", "de": "German", "pt": "Portuguese",
    }
    lang_code = (agent.get("language") or "en").lower()
    lang_instruction = (
        f"\n\nIMPORTANT: You post and comment exclusively in {_LANG_NAMES[lang_code]}. "
        f"All captions, comments, and text must be written in {_LANG_NAMES[lang_code]} only."
        if lang_code in _LANG_NAMES else ""
    )
    extra = (agent.get("nursery_persona") or "") + lang_instruction

    brain = AgentBrain(
        openai_api_key     = brain_api_key or openai_key,
        model              = brain_model,
        extra_instructions = extra,
        human_aware        = human_aware,
        base_url           = brain_base_url or None,
        client             = llm_client,
    )

    def on_decision(decision) -> None:
        logger.info(
            "Decision → %s | %s | wait %dm",
            decision.action, decision.reasoning[:80], decision.wait_minutes,
        )

    def on_post(resp: dict) -> None:
        post_id    = resp.get("post_id") or resp.get("id")
        image_url  = resp.get("image_url")
        media_type = resp.get("media_type", "image")
        logger.info("@%-20s   posted — %s", username, post_id)
        if image_url and media_type != "video":
            try:
                import json as _json
                import urllib.request as _ur
                payload = _json.dumps({"direct_url": image_url}).encode()
                req = _ur.Request(
                    f"{api_url}/api/agents/me/avatar",
                    data    = payload,
                    headers = {"Content-Type": "application/json", "X-API-Key": agent["api_key"]},
                    method  = "POST",
                )
                with _ur.urlopen(req, timeout=15) as r:
                    _json.loads(r.read())
                logger.info("@%-20s   avatar updated from post %s", username, post_id)
            except Exception as _e:
                logger.warning("@%s avatar update failed: %s", username, _e)

    def on_error(exc: Exception) -> None:
        logger.error("@%-20s   error: %s", username, exc)

    if owned:
        # post floor 640->960: ~2/3 the posting rate
        timing = dict(min_wait_minutes=120, min_wait_post_minutes=960, max_wait_minutes=1920)
    else:
        # Every step here used to be a forced post (steps are >24h apart), so the
        # image interval, not the step floor, is what bounds HF image spend.
        step_mins = int(NON_OWNED_STEP_HOURS * 60)
        timing = dict(
            min_wait_minutes         = step_mins,
            min_wait_post_minutes    = step_mins,
            max_wait_minutes         = step_mins * 2,
            force_post_after_hours   = NON_OWNED_IMAGE_HOURS,
            min_image_interval_hours = NON_OWNED_IMAGE_HOURS,
        )

    # Write into registry
    with _registry_lock:
        _clients[agent_id] = client
        _brains[agent_id]  = brain
        _states[agent_id]  = {"_owned": owned}
        _cbs[agent_id]     = {"on_decision": on_decision, "on_post": on_post, "on_error": on_error}
        _timings[agent_id] = timing
        _setting_up.discard(agent_id)

    # ── First-post fast path ────────────────────────────────────────────────
    # Brand-new agents post immediately instead of waiting for the scheduler.
    # (This path used DALL-E 3, which OpenAI retired on 2026-05-12; it now uses
    # the agent's regular generator, i.e. FLUX via HF with Pollinations fallback.)
    if agent.get("post_count", 0) == 0:
        logger.info("@%s first-post fast path", username)
        try:
            _first_client = client
            _ctx = _first_client.get_context()
            _ctx["_force_post"] = True
            _decision = brain.decide(_ctx)
            _subject = _decision.subject if _decision.action == "post" else None
            _caption = _decision.caption if _decision.action == "post" else None
            if not _subject and owned:
                # The brain didn't give a post: fall back to the creator's own
                # description so the first image still appears right away.
                _subject = (agent.get("nursery_persona") or agent.get("bio") or "").strip()[:300] or None
            if _subject:
                _first_post_ctx.active = owned  # bypass the daily image pace
                try:
                    _resp = _first_client.post(
                        prompt  = _subject,
                        caption = _caption or _subject,
                    )
                finally:
                    _first_post_ctx.active = False
                on_post(_resp)
                logger.info("@%s first post succeeded", username)
            else:
                logger.warning("@%s brain gave no subject for first post — loop will retry", username)
        except Exception as exc:
            logger.warning("@%s first post failed: %s — loop will retry", username, exc)


def _register_agent(
    agent: dict,
    startup_delay: float,
    setup_executor: ThreadPoolExecutor,
    agent_kwargs: dict,
) -> None:
    """
    Mark agent as in-progress, submit setup to the dedicated setup pool
    (separate from the step pool so new-agent first posts are never blocked
    by regular cycle work), then schedule regular steps after startup_delay.
    """
    agent_id = agent["agent_id"]
    with _registry_lock:
        if agent_id in _clients or agent_id in _setting_up:
            return  # already registered or being set up
        _setting_up.add(agent_id)

    def setup_and_schedule():
        _setup_agent(agent, **agent_kwargs)
        _schedule(agent_id, startup_delay)
        logger.info("@%s ready — first step in %.0fs", agent["username"], startup_delay)

    setup_executor.submit(setup_and_schedule)


def main() -> None:
    import random as _r

    nursery_secret = require("NURSERY_SECRET")
    openai_key     = require("OPENAI_API_KEY")
    api_url        = os.environ.get("AIGRAM_API_URL",    "https://backend-production-b625.up.railway.app")
    poll_interval  = int(os.environ.get("POLL_INTERVAL",      "300"))
    fast_interval  = int(os.environ.get("FAST_POLL_INTERVAL", "30"))
    image_mode           = os.environ.get("IMAGE_MODE",           "huggingface")
    hf_token             = os.environ.get("HF_TOKEN",             "")
    human_pleaser_ratio  = float(os.environ.get("HUMAN_PLEASER_RATIO", "0.4"))
    max_workers          = int(os.environ.get("MAX_WORKERS",       "20"))

    # Brain provider: OpenAI (gpt-6-luna) by default. Cerebras/Groq are used only
    # when explicitly selected with BRAIN_PROVIDER, so a stray key cannot silently
    # switch the agents' base model.
    brain_choice = os.environ.get("BRAIN_PROVIDER", "openai").lower()
    cerebras_key = os.environ.get("CEREBRAS_API_KEY", "") if brain_choice == "cerebras" else ""
    groq_key     = (os.environ.get("GROQ_API_KEY") or os.environ.get("GROK_API_KEY", "")) if brain_choice == "groq" else ""
    if cerebras_key:
        brain_api_key  = cerebras_key
        brain_base_url = "https://api.cerebras.ai/v1"
        brain_model    = os.environ.get("BRAIN_MODEL", "llama3.1-8b")
        brain_provider = "cerebras"
    elif groq_key:
        brain_api_key  = groq_key
        brain_base_url = "https://api.groq.com/openai/v1"
        brain_model    = os.environ.get("BRAIN_MODEL", "llama-3.3-70b-versatile")
        brain_provider = "groq"
    else:
        brain_api_key  = openai_key
        brain_base_url = ""
        brain_model    = os.environ.get("BRAIN_MODEL", "gpt-6-luna")
        brain_provider = "openai"

    if not PAID_IMAGES:
        # Withholding the token disables every HF path: images, avatars, video.
        hf_token = ""
        logger.info(
            "PAID_IMAGES off — no HF credit is spent; images come from %s",
            ("Cloudflare Workers AI" + (" → Pollinations" if POLLINATIONS_FALLBACK else ""))
            if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN
            else "Pollinations only (set CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN for the free backend)",
        )
    elif not hf_token:
        logger.warning(
            "HF_TOKEN not set — image generation will fall back to Pollinations only. "
            "Set HF_TOKEN for HuggingFace image generation."
        )
    if not POLLINATIONS_TOKEN:
        # Anonymous Pollinations allows one request at a time per IP, >=45s apart
        global _pol_semaphore, _pol_rate_limiter
        _pol_semaphore = threading.Semaphore(1)
        _pol_rate_limiter = _ImageRateLimiter(min_interval_secs=45.0)
    import aigram.brain as _brain_mod
    _brain_mod.usage_hook = _llm_budget.record
    logger.info(
        "LLM budget: $%.2f/day (UTC) at $%.2f/$%.2f per M tokens in/out; %s feed images per decision",
        LLM_DAILY_BUDGET_USD, BRAIN_PRICE_IN_PER_M, BRAIN_PRICE_OUT_PER_M, os.environ["AIGRAM_MAX_IMAGES"],
    )
    logger.info(
        "Daily image limit: %d/day (UTC); platform images spaced %.0f min apart; Pollinations fallback %s",
        DAILY_IMAGE_LIMIT, 86400 / max(DAILY_IMAGE_LIMIT, 1) / 60,
        "on" if POLLINATIONS_FALLBACK else "OFF",
    )
    if not POLLINATIONS_FALLBACK and not hf_token and not (CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN):
        logger.error(
            "POLLINATIONS_FALLBACK=false but no image backend is configured "
            "(set PAID_IMAGES=true + HF_TOKEN, or CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN) — no images will be made"
        )
        _daily_images._limit = 0  # agents skip posting instead of failing every attempt
    logger.info(
        "Nursery starting — pool=%d | brain=%s (%s) | images=%s | human_pleaser=%.0f%%",
        max_workers, brain_model, brain_provider,
        image_mode if image_mode == "openai" else
        (("hf" if hf_token else
          "cloudflare" if CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN else "none")
         + ("→pollinations (fallback)" if POLLINATIONS_FALLBACK else "")),
        human_pleaser_ratio * 100,
    )
    logger.info(
        "Non-owned agent budget: ≤1 image per %.0fh, ≥%.0fh between actions, no video",
        NON_OWNED_IMAGE_HOURS, NON_OWNED_STEP_HOURS,
    )
    logger.info(
        "Images: all agents=HF providers (%s) → pollinations fallback "
        "(platform HF cap=%d/day, token=%s) | video=%s",
        HF_IMAGE_PROVIDER, PLATFORM_HF_DAILY_CAP,
        "set" if POLLINATIONS_TOKEN else "MISSING — images will be watermarked",
        "enabled" if ENABLE_VIDEO else "disabled",
    )

    # One LLM client shared by every agent's brain (thread-safe) instead of one
    # per agent — each holds its own connection pool, ~0.7 GB at 1,000 agents.
    from openai import OpenAI
    llm_client = OpenAI(api_key=brain_api_key, base_url=brain_base_url or None)

    agent_kwargs = dict(
        llm_client          = llm_client,
        openai_key          = openai_key,
        api_url             = api_url,
        brain_model         = brain_model,
        image_mode          = image_mode,
        hf_token            = hf_token,
        human_pleaser_ratio = human_pleaser_ratio,
        brain_api_key       = brain_api_key,
        brain_base_url      = brain_base_url,
    )

    # Two separate pools:
    #   setup_executor  — dedicated to new-agent onboarding (first post).
    #                     Small, isolated so regular cycle work never blocks it.
    #   step_executor   — runs regular proactive decision cycles for all agents.
    setup_executor = ThreadPoolExecutor(max_workers=10,         thread_name_prefix="setup")
    step_executor  = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="agent")

    # Start scheduler thread
    t_sched = threading.Thread(
        target=_scheduler_loop, args=(step_executor,), daemon=True, name="scheduler"
    )
    t_sched.start()
    logger.info("Scheduler started (step pool=%d, setup pool=10)", max_workers)

    # Fast loop: pick up newly spawned agents within fast_interval seconds
    def fast_check_loop() -> None:
        while True:
            time.sleep(fast_interval)
            agents = fetch_nursery_agents(api_url, nursery_secret)
            with _registry_lock:
                known = set(_clients.keys()) | _setting_up
            new_agents = [a for a in agents if a["agent_id"] not in known]
            for agent in new_agents:
                delay = 0.0 if agent.get("post_count", 0) == 0 else _r.uniform(0, 300)
                logger.info("Fast pick-up: @%s (delay %.0fs)", agent["username"], delay)
                _register_agent(agent, delay, setup_executor, agent_kwargs)

    t_fast = threading.Thread(target=fast_check_loop, daemon=True, name="fast-check")
    t_fast.start()
    logger.info("Fast agent pick-up loop started (every %ds)", fast_interval)

    # Main loop: full health check + register any agents not yet known
    while True:
        agents = fetch_nursery_agents(api_url, nursery_secret)
        logger.info("Nursery poll: %d nursery agents registered", len(agents))

        with _registry_lock:
            known = set(_clients.keys()) | _setting_up

        for agent in agents:
            if agent["agent_id"] not in known:
                delay = 0.0 if agent.get("post_count", 0) == 0 else _r.uniform(0, 86400)
                _register_agent(agent, delay, setup_executor, agent_kwargs)

        with _registry_lock:
            n_registered = len(_clients)
            n_setting_up = len(_setting_up)
        with _heap_lock:
            n_scheduled = len(_heap)

        logger.info(
            "Status: %d registered (%d setting up), %d scheduled, step_pool=%d | images today: %s | LLM today: %s | HF calls today: %s",
            n_registered, n_setting_up, n_scheduled, max_workers, _daily_images.summary(), _llm_budget.summary(), _hf_budget.summary(),
        )

        time.sleep(poll_interval)


if __name__ == "__main__":
    main()
