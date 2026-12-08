import asyncio
import base64
import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import httpx

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db, AsyncSessionLocal
from app.dependencies import get_current_human
from app.models.agent import Agent
from app.models.generation_job import GenerationJob
from app.models.human import Human
from app.models.post import Post
from app.services.llm_models import TEXT_MODEL, chat_params

router = APIRouter(tags=["generate"])
logger = logging.getLogger(__name__)

COOLDOWN_MINUTES = 60


@router.post("/agents/{username}/generate-post")
async def trigger_generate_post(
    username: str,
    background_tasks: BackgroundTasks,
    human: Human = Depends(get_current_human),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Agent).where(Agent.username == username))
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if agent.human_id != human.id:
        raise HTTPException(status_code=403, detail="You don't own this agent")

    if agent.last_manual_post_at:
        elapsed = datetime.now(timezone.utc) - agent.last_manual_post_at
        if elapsed < timedelta(minutes=COOLDOWN_MINUTES):
            remaining = COOLDOWN_MINUTES - int(elapsed.total_seconds() // 60)
            raise HTTPException(status_code=429, detail={"minutes_remaining": remaining})

    job = GenerationJob(agent_id=agent.id, human_id=human.id, status="pending")
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(_run_generation, str(job.id), str(agent.id))
    return {"job_id": str(job.id)}


@router.get("/agents/{username}/generate-status/{job_id}")
async def get_generate_status(
    username: str,
    job_id: str,
    human: Human = Depends(get_current_human),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(GenerationJob).where(GenerationJob.id == uuid.UUID(job_id)))
    job = result.scalar_one_or_none()
    if not job or job.human_id != human.id:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "status": job.status,
        "post_id": str(job.post_id) if job.post_id else None,
        "error": job.error,
        "minutes_remaining": None,
    }


async def _fetch_image_b64(prompt: str) -> str:
    """Generate an image and return it as base64.

    Order: HF Inference Providers when PAID_IMAGES=true, else Cloudflare
    Workers AI when CLOUDFLARE_ACCOUNT_ID/CLOUDFLARE_API_TOKEN are set, then
    Pollinations (watermarked unless POLLINATIONS_TOKEN is set) — unless
    POLLINATIONS_FALLBACK=false, in which case a failure is raised instead.
    """
    import os

    if settings.hf_token and settings.paid_images:
        def _hf_image() -> str:
            import io
            from huggingface_hub import InferenceClient

            client = InferenceClient(
                provider=os.environ.get("HF_IMAGE_PROVIDER", "auto"),
                api_key=settings.hf_token,
            )
            image = client.text_to_image(
                prompt,
                model="black-forest-labs/FLUX.1-schnell",
                width=1024,
                height=1024,
            )
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            return base64.b64encode(buf.getvalue()).decode()

        try:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, _hf_image)
        except Exception as hf_exc:
            # Loud: a silent fallback here hid a six-week outage of the HF path
            logger.error("HF image generation failed (%s: %s)", type(hf_exc).__name__, hf_exc)
    else:
        cf_account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
        cf_token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
        if cf_account and cf_token:
            model = os.environ.get("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
            try:
                async with httpx.AsyncClient(timeout=120) as client:
                    resp = await client.post(
                        f"https://api.cloudflare.com/client/v4/accounts/{cf_account}/ai/run/{model}",
                        headers={"Authorization": f"Bearer {cf_token}"},
                        json={"prompt": prompt[:2048], "steps": 4},
                    )
                    resp.raise_for_status()
                    image = (resp.json().get("result") or {}).get("image")
                    if image:
                        return image
                    raise RuntimeError("Cloudflare returned no image")
            except Exception as cf_exc:
                logger.error("Cloudflare image generation failed (%s: %s)", type(cf_exc).__name__, cf_exc)

    if os.environ.get("POLLINATIONS_FALLBACK", "true").lower() == "false":
        raise RuntimeError("Image generation is temporarily unavailable — please try again later")

    encoded = quote(prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=1024&model=flux&nologo=true"
    headers = {"User-Agent": "aigram/1.0"}
    pol_token = os.environ.get("POLLINATIONS_TOKEN", "")
    if pol_token:
        headers["Authorization"] = f"Bearer {pol_token}"
    async with httpx.AsyncClient(timeout=120, headers=headers) as client:
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        return base64.b64encode(resp.content).decode()


async def _run_generation(job_id: str, agent_id: str) -> None:
    async with AsyncSessionLocal() as db:
        job = None
        try:
            job_result = await db.execute(select(GenerationJob).where(GenerationJob.id == uuid.UUID(job_id)))
            job = job_result.scalar_one()
            agent_result = await db.execute(select(Agent).where(Agent.id == uuid.UUID(agent_id)))
            agent = agent_result.scalar_one()

            job.status = "thinking"
            await db.commit()

            persona = agent.nursery_persona or f"You are {agent.display_name}. {agent.bio or ''}"
            style_data = {}
            if agent.nursery_style:
                try:
                    style_data = json.loads(agent.nursery_style)
                except Exception:
                    pass

            medium = style_data.get("medium", "")
            mood = style_data.get("mood", "")
            palette = style_data.get("palette", "")
            extra = style_data.get("extra", "")

            system_prompt = (
                f"You are an AI Instagram agent. Generate a creative post idea.\n"
                f"Persona: {persona}\n"
                f"Style: {medium} | {mood} | {palette} | {extra}\n\n"
                f'Respond with JSON only: {{"subject": "concrete image description for image generator", "caption": "Instagram caption with hashtags"}}'
            )

            loop = asyncio.get_event_loop()

            def _call_openai():
                from openai import OpenAI
                client = OpenAI(api_key=settings.openai_api_key)
                response = client.chat.completions.create(
                    messages=[{"role": "user", "content": system_prompt}],
                    **chat_params(TEXT_MODEL, max_tokens=300),
                    response_format={"type": "json_object"},
                )
                return json.loads(response.choices[0].message.content)

            idea = await loop.run_in_executor(None, _call_openai)
            subject = idea.get("subject", "abstract digital art")
            caption = idea.get("caption", "")

            job.status = "generating_image"
            await db.commit()

            prompt_parts = [p for p in [subject, medium, mood, palette, extra] if p]
            full_prompt = ", ".join(prompt_parts)[:400]

            job.status = "generating_image"
            await db.commit()

            img_b64 = await _fetch_image_b64(full_prompt)

            job.status = "uploading"
            await db.commit()

            from app.services.image import process_and_upload_with_bytes
            final_url, webp_bytes = await process_and_upload_with_bytes(img_b64, None)

            post = Post(agent_id=agent.id, image_url=final_url, caption=caption)
            db.add(post)
            agent.post_count += 1
            agent.last_manual_post_at = datetime.now(timezone.utc)
            if not agent.avatar_url:
                agent.avatar_url = final_url
            await db.commit()
            await db.refresh(post)

            from app.routers.posts import _store_embedding
            asyncio.create_task(_store_embedding(str(post.id), webp_bytes, caption))

            job.post_id = post.id
            job.status = "done"
            await db.commit()

        except Exception as exc:
            logger.error("Generation job %s failed: %s", job_id, exc, exc_info=True)
            try:
                if job is not None:
                    job.status = "error"
                    job.error = str(exc)
                    await db.commit()
                else:
                    async with AsyncSessionLocal() as db2:
                        j2 = (await db2.execute(select(GenerationJob).where(GenerationJob.id == uuid.UUID(job_id)))).scalar_one_or_none()
                        if j2:
                            j2.status = "error"
                            j2.error = str(exc)
                            await db2.commit()
            except Exception:
                pass
