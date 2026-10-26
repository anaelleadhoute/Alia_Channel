"""
Instagram carousel publishing.

Two entry points, both ending in the same Instagram Graph API carousel
publish sequence:

  A) Manual upload — admin exports images from Canva by hand and uploads
     them via the dashboard.
  B) Direct from Canva — admin picks an already-designed carousel from the
     "ALIA carrousels" Canva folder; we export its pages via the Canva
     Export API, download them, and publish straight to Instagram. No
     Canva Autofill/dynamic fields involved — the design itself is always
     made by hand in Canva, only the *publishing* is automated.

Instagram side ("API setup with Instagram login" flow, i.e. graph.instagram.com):
  1. POST /{ig-id}/media  (per image, is_carousel_item=true) -> creation_id
  2. POST /{ig-id}/media  (media_type=CAROUSEL, children=[...], caption)   -> carousel creation_id
  3. POST /{ig-id}/media_publish (creation_id=carousel id)                -> published media id
"""
import asyncio
import base64
import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path

import anthropic
import httpx
import pytz
from fastapi import APIRouter, File, Form, UploadFile

from api.routes.canva import get_valid_access_token
from api.routes.settings import get_setting, set_setting
from db.database import get_db

router = APIRouter()

META_ACCESS_TOKEN = os.getenv("META_ACCESS_TOKEN", "")
META_IG_ACCOUNT_ID = os.getenv("META_IG_ACCOUNT_ID", "")
GRAPH_BASE = "https://graph.instagram.com/v21.0"
PUBLIC_BASE_URL = "https://alia-channel.com"
IL_TZ = pytz.timezone("Asia/Jerusalem")

CANVA_API_BASE = "https://api.canva.com/rest/v1"
CANVA_CAROUSEL_FOLDER_ID = "FAHSc8sf3pA"  # "ALIA carrousels" folder on Canva

STATIC_DIR = Path("/app/static/instagram")
STATIC_DIR.mkdir(parents=True, exist_ok=True)

anthropic_client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

IG_CAPTION_PROMPT = """Tu es rédacteur pour AL.IA Channel, un média Instagram pour les olim francophones en Israël.

Voici la première page d'un carrousel Instagram déjà designé sur Canva (image ci-jointe). Lis le texte visible sur cette image pour comprendre le sujet du carrousel.

Rédige une légende Instagram en français pour ce carrousel :
- Commence par un hook accrocheur en une phrase, qui donne envie de swiper le carrousel
- 2-3 phrases qui donnent un aperçu utile du contenu, sans tout dévoiler
- Une phrase d'appel à l'action (swiper jusqu'au bout, enregistrer le post, le partager avec quelqu'un que ça peut aider)
- Termine par 5 à 8 hashtags pertinents (mélange de hashtags sur l'alya, Israël, olim, et le sujet précis)

Ton : chaleureux, utile, communautaire — jamais commercial ou "vendeur". Émojis avec modération (2 à 4 max).

Réponds uniquement avec le texte de la légende, sans JSON, sans commentaire."""

MIN_IMAGES = 2  # minimum for a *carousel* specifically — 1 image publishes as a plain photo instead
MAX_IMAGES = 10
MAX_UPLOAD_AGE_SECONDS = 24 * 3600  # housekeeping: drop stale uploads on each publish


def _cleanup_old_uploads():
    cutoff = time.time() - MAX_UPLOAD_AGE_SECONDS
    for f in STATIC_DIR.glob("*"):
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def _save_bytes(content: bytes, ext: str = ".jpg") -> str:
    filename = f"{uuid.uuid4().hex}{ext}"
    (STATIC_DIR / filename).write_bytes(content)
    return f"{PUBLIC_BASE_URL}/instagram/{filename}"


def _parse_il_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = IL_TZ.localize(parsed)
    return parsed


async def _get_published_design_ids() -> list[str]:
    raw = await get_setting("instagram_published_canva_designs")
    return json.loads(raw) if raw else []


async def _mark_design_published(design_id: str):
    ids = await _get_published_design_ids()
    if design_id not in ids:
        ids.append(design_id)
        await set_setting("instagram_published_canva_designs", json.dumps(ids))


async def _wait_until_finished(client: httpx.AsyncClient, creation_id: str, max_tries: int = 15):
    """Poll an Instagram media container until it's finished processing."""
    for _ in range(max_tries):
        resp = await client.get(
            f"{GRAPH_BASE}/{creation_id}",
            params={"fields": "status_code", "access_token": META_ACCESS_TOKEN},
        )
        data = resp.json()
        status = data.get("status_code")
        if status == "FINISHED":
            return
        if status == "ERROR":
            raise RuntimeError(f"Instagram failed to process container {creation_id}: {data}")
        await asyncio.sleep(2)
    raise RuntimeError(f"Timed out waiting for container {creation_id} to finish processing")


async def _publish_carousel_from_urls(client: httpx.AsyncClient, image_urls: list[str], caption: str) -> dict:
    if len(image_urls) < MIN_IMAGES:
        return {
            "ok": False,
            "error": f"Only {len(image_urls)} image(s) to publish — refusing to post as a single image "
                     f"instead of a carousel (need at least {MIN_IMAGES}).",
        }

    child_ids = []
    for url in image_urls:
        resp = await client.post(
            f"{GRAPH_BASE}/{META_IG_ACCOUNT_ID}/media",
            data={"image_url": url, "is_carousel_item": "true", "access_token": META_ACCESS_TOKEN},
        )
        data = resp.json()
        if "id" not in data:
            return {"ok": False, "error": f"Failed to create item container: {data}"}
        child_ids.append(data["id"])

    # Belt-and-suspenders: re-check after the loop too, in case some future
    # change makes it possible to fall through without early-returning above.
    if len(child_ids) < MIN_IMAGES:
        return {
            "ok": False,
            "error": f"Only {len(child_ids)} item container(s) succeeded — refusing to publish a "
                     f"single-image carousel (need at least {MIN_IMAGES}).",
        }

    for cid in child_ids:
        await _wait_until_finished(client, cid)

    resp = await client.post(
        f"{GRAPH_BASE}/{META_IG_ACCOUNT_ID}/media",
        data={
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
            "caption": caption,
            "access_token": META_ACCESS_TOKEN,
        },
    )
    data = resp.json()
    if "id" not in data:
        return {"ok": False, "error": f"Failed to create carousel container: {data}"}
    carousel_id = data["id"]

    await _wait_until_finished(client, carousel_id)

    resp = await client.post(
        f"{GRAPH_BASE}/{META_IG_ACCOUNT_ID}/media_publish",
        data={"creation_id": carousel_id, "access_token": META_ACCESS_TOKEN},
    )
    data = resp.json()
    if "id" not in data:
        return {"ok": False, "error": f"Failed to publish: {data}"}

    media_id = data["id"]
    permalink = None
    try:
        resp = await client.get(
            f"{GRAPH_BASE}/{media_id}", params={"fields": "permalink", "access_token": META_ACCESS_TOKEN}
        )
        permalink = resp.json().get("permalink")
    except Exception:
        pass

    return {"ok": True, "media_id": media_id, "permalink": permalink}


async def _publish_single_photo_from_url(client: httpx.AsyncClient, image_url: str, caption: str) -> dict:
    """Some Canva designs (announcements, milestone graphics) are genuinely
    one page, not a carousel draft — publish those as a plain photo post."""
    resp = await client.post(
        f"{GRAPH_BASE}/{META_IG_ACCOUNT_ID}/media",
        data={"image_url": image_url, "caption": caption, "access_token": META_ACCESS_TOKEN},
    )
    data = resp.json()
    if "id" not in data:
        return {"ok": False, "error": f"Failed to create media container: {data}"}
    creation_id = data["id"]

    await _wait_until_finished(client, creation_id)

    resp = await client.post(
        f"{GRAPH_BASE}/{META_IG_ACCOUNT_ID}/media_publish",
        data={"creation_id": creation_id, "access_token": META_ACCESS_TOKEN},
    )
    data = resp.json()
    if "id" not in data:
        return {"ok": False, "error": f"Failed to publish: {data}"}

    media_id = data["id"]
    permalink = None
    try:
        resp = await client.get(
            f"{GRAPH_BASE}/{media_id}", params={"fields": "permalink", "access_token": META_ACCESS_TOKEN}
        )
        permalink = resp.json().get("permalink")
    except Exception:
        pass

    return {"ok": True, "media_id": media_id, "permalink": permalink}


async def _publish_from_urls(client: httpx.AsyncClient, image_urls: list[str], caption: str) -> dict:
    """Publish as a single photo (1 image) or a carousel (2-MAX_IMAGES)."""
    if len(image_urls) == 1:
        return await _publish_single_photo_from_url(client, image_urls[0], caption)
    if len(image_urls) > MAX_IMAGES:
        return {"ok": False, "error": f"Trop d'images ({len(image_urls)}) — Instagram accepte au maximum {MAX_IMAGES}."}
    return await _publish_carousel_from_urls(client, image_urls, caption)


@router.post("/publish")
async def publish_carousel(images: list[UploadFile] = File(...), caption: str = Form("")):
    """Manual flow: admin uploads already-exported images from Canva."""
    if not META_ACCESS_TOKEN or not META_IG_ACCOUNT_ID:
        return {"ok": False, "error": "Instagram isn't configured (META_ACCESS_TOKEN / META_IG_ACCOUNT_ID missing)"}

    if len(images) < 1 or len(images) > MAX_IMAGES:
        return {"ok": False, "error": f"Entre 1 et {MAX_IMAGES} images (got {len(images)})"}

    _cleanup_old_uploads()

    saved_urls = []
    for img in images:
        ext = Path(img.filename or "image.jpg").suffix or ".jpg"
        saved_urls.append(_save_bytes(await img.read(), ext))

    async with httpx.AsyncClient(timeout=60) as client:
        try:
            return await _publish_from_urls(client, saved_urls, caption)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}


@router.post("/generate-caption")
async def generate_caption(design_id: str = Form(...)):
    """AI-generated Instagram caption, read directly off the carousel's first
    slide (via vision) rather than the Canva file's title — the slide design
    itself stays fully manual in Canva, only this caption text is automated."""
    try:
        canva_token = await get_valid_access_token()
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}

    async with httpx.AsyncClient(timeout=60) as client:
        try:
            urls = await _export_design_images(client, canva_token, design_id, pages=[1])
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        img_resp = await client.get(urls[0])
        image_b64 = base64.b64encode(img_resp.content).decode()

    response = await anthropic_client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=400,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image_b64}},
                    {"type": "text", "text": IG_CAPTION_PROMPT},
                ],
            }
        ],
    )
    caption = response.content[0].text.strip()
    return {"ok": True, "caption": caption}


@router.get("/canva-carousels")
async def list_canva_carousels():
    """List designs in the 'ALIA carrousels' Canva folder for the dashboard picker."""
    try:
        token = await get_valid_access_token()
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{CANVA_API_BASE}/folders/{CANVA_CAROUSEL_FOLDER_ID}/items",
            headers={"Authorization": f"Bearer {token}"},
            params={"item_types": "design"},
        )
    if resp.status_code != 200:
        return {"ok": False, "error": f"Canva folder list failed: {resp.text}"}

    published = set(await _get_published_design_ids())
    items = []
    for entry in resp.json().get("items", []):
        d = entry.get("design")
        if not d:
            continue
        items.append(
            {
                "design_id": d["id"],
                "title": d.get("title", ""),
                "thumbnail_url": (d.get("thumbnail") or {}).get("url"),
                "page_count": d.get("page_count"),
                "updated_at": d.get("updated_at"),
                "already_published": d["id"] in published,
            }
        )
    items.sort(key=lambda x: x["updated_at"] or 0, reverse=True)
    return {"ok": True, "items": items}


async def _export_design_images(
    client: httpx.AsyncClient, token: str, design_id: str, pages: list[int] | None = None
) -> list[str]:
    fmt = {"type": "jpg", "quality": 85}
    if pages:
        fmt["pages"] = pages
    resp = await client.post(
        f"{CANVA_API_BASE}/exports",
        headers={"Authorization": f"Bearer {token}"},
        json={"design_id": design_id, "format": fmt},
    )
    data = resp.json()
    job = data.get("job")
    if not job:
        raise RuntimeError(f"Canva export failed to start: {data}")
    job_id = job["id"]

    for _ in range(30):
        resp = await client.get(f"{CANVA_API_BASE}/exports/{job_id}", headers={"Authorization": f"Bearer {token}"})
        data = resp.json()
        status = data["job"]["status"]
        if status == "success":
            return data["job"]["urls"]
        if status == "failed":
            raise RuntimeError(f"Canva export failed: {data}")
        await asyncio.sleep(2)
    raise RuntimeError("Timed out waiting for Canva export to finish")


async def _export_and_publish(design_id: str, caption: str) -> dict:
    """Export the design's current pages from Canva right now, then publish them."""
    try:
        canva_token = await get_valid_access_token()
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}

    _cleanup_old_uploads()

    async with httpx.AsyncClient(timeout=60) as client:
        try:
            export_urls = await _export_design_images(client, canva_token, design_id)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}

        if len(export_urls) < 1 or len(export_urls) > MAX_IMAGES:
            return {
                "ok": False,
                "error": f"Ce design a {len(export_urls)} pages — Instagram accepte au maximum {MAX_IMAGES}.",
            }

        saved_urls = []
        for url in export_urls:
            resp = await client.get(url)
            saved_urls.append(_save_bytes(resp.content, ".jpg"))

        try:
            result = await _publish_from_urls(client, saved_urls, caption)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}

    if result.get("ok"):
        await _mark_design_published(design_id)
    return result


@router.post("/publish-from-canva")
async def publish_from_canva(
    design_id: str = Form(...),
    caption: str = Form(""),
    design_title: str = Form(""),
    thumbnail_url: str = Form(""),
    scheduled_at: str = Form(None),
):
    """Direct flow: export a design already sitting in the Canva folder, then publish it.

    If scheduled_at is a future datetime, the post is queued instead of published
    immediately — /fire-scheduled (called by the cron dispatcher) re-exports the
    design fresh at send time, so any edits made in Canva after scheduling are
    picked up automatically.
    """
    if not META_ACCESS_TOKEN or not META_IG_ACCOUNT_ID:
        return {"ok": False, "error": "Instagram isn't configured (META_ACCESS_TOKEN / META_IG_ACCOUNT_ID missing)"}

    if scheduled_at:
        send_time = _parse_il_datetime(scheduled_at)
        if (send_time - datetime.now(IL_TZ)).total_seconds() > 0:
            async with get_db() as db:
                await db.execute(
                    "INSERT INTO scheduled_instagram_posts (design_id, design_title, caption, send_at, sent, thumbnail_url) VALUES (?,?,?,?,0,?)",
                    (design_id, design_title, caption, send_time.isoformat(), thumbnail_url),
                )
                await db.commit()
            return {"ok": True, "scheduled": True, "send_at": send_time.isoformat()}

    return await _export_and_publish(design_id, caption)


@router.get("/scheduled")
async def list_scheduled_instagram():
    async with get_db() as db:
        cursor = await db.execute("SELECT * FROM scheduled_instagram_posts WHERE sent = 0 ORDER BY send_at ASC")
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


@router.delete("/scheduled/{post_id}")
async def delete_scheduled_instagram(post_id: int):
    async with get_db() as db:
        await db.execute("DELETE FROM scheduled_instagram_posts WHERE id = ? AND sent = 0", (post_id,))
        await db.commit()
    return {"ok": True}


@router.patch("/scheduled/{post_id}")
async def update_scheduled_instagram(post_id: int, caption: str = Form(...)):
    async with get_db() as db:
        await db.execute(
            "UPDATE scheduled_instagram_posts SET caption = ? WHERE id = ? AND sent = 0", (caption, post_id)
        )
        await db.commit()
    return {"ok": True}


@router.post("/fire-scheduled")
async def fire_scheduled_instagram():
    """Called every 15 min by the cron dispatcher, mirrors fire-scheduled-manual."""
    now = datetime.now(IL_TZ)
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id FROM scheduled_instagram_posts WHERE sent = 0 AND send_at <= ?", (now.isoformat(),)
        )
        due_ids = [r["id"] for r in await cursor.fetchall()]

    fired = 0
    checked = 0
    for post_id in due_ids:
        # Atomically claim the row (sent: 0 -> -1) so a concurrent call — a
        # manual retry overlapping the next cron tick, or two adjacent ticks
        # if a slow multi-image publish runs past 15 min — can't grab the
        # same row twice and publish it more than once.
        async with get_db() as db:
            cursor = await db.execute(
                "UPDATE scheduled_instagram_posts SET sent = -1 WHERE id = ? AND sent = 0", (post_id,)
            )
            await db.commit()
            claimed = cursor.rowcount == 1

        if not claimed:
            continue
        checked += 1

        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM scheduled_instagram_posts WHERE id = ?", (post_id,))
            row = dict(await cursor.fetchone())

        result = await _export_and_publish(row["design_id"], row["caption"] or "")
        async with get_db() as db:
            if result.get("ok"):
                await db.execute(
                    "UPDATE scheduled_instagram_posts SET sent = 1, media_id = ?, permalink = ?, error = NULL WHERE id = ?",
                    (result.get("media_id"), result.get("permalink"), post_id),
                )
                fired += 1
            else:
                # Release the claim so it's retried on a later tick instead of stuck at -1.
                await db.execute(
                    "UPDATE scheduled_instagram_posts SET sent = 0, error = ? WHERE id = ?",
                    (result.get("error"), post_id),
                )
            await db.commit()

    return {"ok": True, "fired": fired, "checked": checked}
