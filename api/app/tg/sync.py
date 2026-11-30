from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.db.models import Channel, Comment, CommentTgReaction, Poll, PollOption, Post, TgReaction
from app.db.repo import (
    compute_merged_comment_reactions,
    compute_merged_poll,
    compute_merged_reactions,
    find_post_by_channel_tg_msg,
    get_active_channel,
    get_post_by_id,
    make_reaction_key,
    serialize_post,
)
from app.exports import generate_exports
from app.routes.upload import SSEPublishFn, invoke_sse_publish
from app.tg.client import (
    TelegramService,
    _extract_poll_dict,
    _extract_reactions_list,
    _render_entities_to_html,
)

logger = logging.getLogger(__name__)

try:
    from pyrogram.errors import FloodWait as _PyroFloodWait
except Exception:
    _PyroFloodWait = None  # type: ignore[assignment]

try:
    from tgc.pyro.crawl import (  # type: ignore[import-not-found]
        ChannelBannedError,
        check_chat_banned,
    )
except Exception:

    class ChannelBannedError(Exception):
        """Raised when a Telegram channel is banned, restricted, deactivated, or inaccessible."""

    def check_chat_banned(chat: Any) -> str | None:
        is_restricted = bool(getattr(chat, "is_restricted", False))
        is_banned = bool(getattr(chat, "is_banned", False))
        is_deactivated = bool(getattr(chat, "is_deactivated", False))
        restrictions = getattr(chat, "restrictions", None) or []

        if is_restricted or is_banned or is_deactivated or restrictions:
            terms: list[str] = []
            if is_banned:
                terms.append("banned")
            if is_restricted:
                terms.append("restricted")
            if is_deactivated:
                terms.append("deactivated")
            status = "/".join(terms) if terms else "banned or restricted"
            title = getattr(chat, "title", None) or getattr(chat, "id", "unknown")
            return f"Chat '{title}' is {status} by Telegram!"
        return None


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_flood_wait(exc: Exception) -> float | None:
    if _PyroFloodWait is not None and isinstance(exc, _PyroFloodWait):
        val = getattr(exc, "value", None)
        if isinstance(val, (int, float)):
            return float(val)
    if type(exc).__name__ == "FloodWait":
        val = getattr(exc, "value", None)
        if isinstance(val, (int, float)):
            return float(val)
    return None


_PUBLIC_VOTERS_RE = re.compile(
    r'<span\s+class="tgme_widget_message_voters"[^>]*>\s*([^<]+?)\s*</span>',
    re.IGNORECASE,
)
_PUBLIC_POLL_OPTION_RE = re.compile(
    r'<div\s+class="tgme_widget_message_poll_option_percent"[^>]*>\s*(\d+)%\s*</div>.*?'
    r'class="tgme_widget_message_poll_option_bar[^"]*"[^>]*style="width:\s*([0-9.]+)%"',
    re.IGNORECASE | re.DOTALL,
)


def _parse_human_vote_count(raw: str) -> int | None:
    cleaned = raw.strip().replace(",", "").replace(" ", "").upper()
    if not cleaned:
        return None
    mult = 1.0
    if cleaned.endswith("K"):
        mult = 1000.0
        cleaned = cleaned[:-1]
    elif cleaned.endswith("M"):
        mult = 1_000_000.0
        cleaned = cleaned[:-1]
    try:
        return max(0, int(round(float(cleaned) * mult)))
    except ValueError:
        return None


def _parse_public_poll_counts(
    html_text: str,
    *,
    username: str,
    tg_msg_id: int,
    option_count: int,
    allow_multiple_answers: bool,
) -> list[int] | None:
    """Reconstruct integer option voter counts from Telegram's public `t.me/s/` channel preview HTML."""
    clean_user = username.lstrip("@").strip()
    marker = f'data-post="{clean_user}/{tg_msg_id}"'
    start = html_text.find(marker)
    if start < 0:
        return None
    next_marker = html_text.find(f'data-post="{clean_user}/', start + len(marker))
    block = html_text[start : next_marker if next_marker > start else len(html_text)]
    if "tgme_widget_message_poll" not in block:
        return None

    voters_m = _PUBLIC_VOTERS_RE.search(block)
    if not voters_m:
        return None
    total_voters = _parse_human_vote_count(voters_m.group(1))
    if total_voters is None:
        return None
    if total_voters == 0:
        return [0] * option_count

    opt_matches = _PUBLIC_POLL_OPTION_RE.findall(block)
    if len(opt_matches) != option_count or option_count <= 0:
        return None

    pcts = [int(p) for p, _ in opt_matches]
    widths = [float(w) for _, w in opt_matches]
    counts = [round(p * total_voters / 100.0) for p in pcts]

    max_w_idx = max(range(option_count), key=lambda i: widths[i])
    if widths[max_w_idx] > 0:
        base_m = max(1, counts[max_w_idx])
        best_score: tuple[float, int] | None = None
        best_counts = counts
        for cand_m in range(max(1, base_m - 2), base_m + 3):
            cand = [round((w / widths[max_w_idx]) * cand_m) for w in widths]
            pct_err = sum(abs(round(c * 100.0 / total_voters) - pcts[i]) for i, c in enumerate(cand))
            width_err = sum(
                abs((c * 100.0 / cand_m) - widths[i]) for i, c in enumerate(cand)
            )
            sum_pen = 0 if (allow_multiple_answers or sum(cand) == total_voters) else 10
            score = (pct_err * 10 + width_err + sum_pen, abs(cand_m - base_m))
            if best_score is None or score < best_score:
                best_score = score
                best_counts = cand
        counts = best_counts

    if not allow_multiple_answers and sum(counts) != total_voters:
        diff = total_voters - sum(counts)
        step = 1 if diff > 0 else -1
        for i in sorted(
            range(option_count),
            key=lambda idx: abs((pcts[idx] * total_voters / 100.0) - counts[idx]),
            reverse=True,
        ):
            if diff == 0:
                break
            if counts[i] + step >= 0:
                counts[i] += step
                diff -= step

    return counts


async def _fetch_public_poll_counts(
    username: str,
    tg_msg_id: int,
    *,
    option_count: int,
    allow_multiple_answers: bool,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[int] | None:
    clean_user = username.lstrip("@").strip()
    if not clean_user:
        return None
    url = f"https://t.me/s/{clean_user}?before={int(tg_msg_id) + 1}"
    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0"},
            transport=transport,
        ) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return None
        return _parse_public_poll_counts(
            resp.text,
            username=clean_user,
            tg_msg_id=int(tg_msg_id),
            option_count=option_count,
            allow_multiple_answers=allow_multiple_answers,
        )
    except Exception:
        logger.debug("Public poll count fetch failed for %s/%s", clean_user, tg_msg_id, exc_info=True)
        return None


class PeriodicReconciler:
    """15-minute overlap safety-net reconciler for Epoch 2 channel views, edits, reactions, polls, and deletions."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        client: Any | None = None,
        telegram_service: TelegramService | None = None,
        sse_publish: SSEPublishFn | None = None,
        overlap_posts: int = 25,
        batch_size: int = 200,
        max_batches: int = 25,
        max_flood_wait_retry_seconds: float = 10.0,
        poll_http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.client = client
        self.telegram_service = telegram_service
        self.sse_publish = sse_publish
        self.overlap_posts = max(1, int(overlap_posts))
        self.batch_size = max(1, int(batch_size))
        self.max_batches = max(1, int(max_batches))
        self.max_flood_wait_retry_seconds = max(0.0, float(max_flood_wait_retry_seconds))
        self._poll_http_transport = poll_http_transport
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()

    def _get_client(self) -> Any | None:
        if self.client is not None:
            return self.client
        if self.telegram_service is not None:
            return self.telegram_service.user_client or self.telegram_service.client
        return None

    async def _emit_sse(self, event: str, data: dict[str, Any]) -> None:
        publish = self.sse_publish or (
            self.telegram_service.sse_publish if self.telegram_service is not None else None
        )
        await invoke_sse_publish(publish, event, data)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="tg-periodic-reconciler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        interval = max(1, int(self.settings.RECONCILE_INTERVAL_SECONDS))
        # Run a quick catch-up reconciliation shortly after startup before entering the periodic sleep
        first_timeout = min(5, interval)
        first_pass = True
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=first_timeout if first_pass else interval,
                )
                break
            except TimeoutError:
                pass
            first_pass = False

            try:
                stats = await self.reconcile_once()
                logger.info("Periodic reconciliation completed: %s", stats)
            except ChannelBannedError as exc:
                logger.error("Periodic reconciliation aborted (channel ban guard): %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Periodic reconciliation iteration failed")

    async def _fetch_batch_safe(
        self,
        tg_client: Any,
        chat_id: int,
        id_range: list[int],
    ) -> list[Any]:
        """Fetch one batch of message IDs, retrying short FloodWaits and wrapping errors as ChannelBannedError."""
        for attempt in range(2):
            try:
                batch = await tg_client.get_messages(chat_id, id_range)
                if batch is None:
                    return []
                return batch if isinstance(batch, list) else [batch]
            except Exception as exc:
                wait_sec = _is_flood_wait(exc)
                if (
                    wait_sec is not None
                    and attempt == 0
                    and wait_sec <= self.max_flood_wait_retry_seconds
                ):
                    logger.warning(
                        "FloodWait (%ss) fetching batch %s..%s; retrying once",
                        wait_sec,
                        id_range[0],
                        id_range[-1],
                    )
                    await asyncio.sleep(wait_sec)
                    continue
                raise ChannelBannedError(
                    f"Failed fetching message batch {id_range[0]}..{id_range[-1]} "
                    f"for channel {chat_id}: {exc}"
                ) from exc
        return []

    async def reconcile_once(self) -> dict[str, Any]:
        """Run a single overlap reconciliation pass against the active Epoch 2 channel.

        Serialized via `self._lock`. Raises `ChannelBannedError` if the channel is
        banned/restricted/inaccessible, returns 0 messages when existing posts are expected,
        or trips the >50% mass-deletion circuit breaker — never wiping existing data.
        """
        async with self._lock:
            return await self._reconcile_once_locked()

    async def _reconcile_once_locked(self) -> dict[str, Any]:
        tg_client = self._get_client()
        if tg_client is None:
            return {"status": "skipped", "reason": "no_client"}

        async with self.session_factory() as session:
            channel = await get_active_channel(session)
            if channel is None or channel.tg_chat_id is None:
                return {"status": "skipped", "reason": "no_active_channel"}

            chat_id = int(channel.tg_chat_id)
            channel_id = channel.id
            disc_chat_id = (
                int(channel.tg_discussion_chat_id)
                if channel.tg_discussion_chat_id is not None
                else None
            )

            # 1. Channel banned / restricted guard
            try:
                chat = await tg_client.get_chat(chat_id)
            except Exception as exc:
                raise ChannelBannedError(
                    f"Failed to access active channel {chat_id}: {exc}"
                ) from exc

            if chat is None:
                raise ChannelBannedError(f"Active channel {chat_id} returned None")

            banned_reason = check_chat_banned(chat)
            if banned_reason:
                raise ChannelBannedError(banned_reason)

            # 2. Compute overlap window from recent non-deleted posts in active channel
            overlap_stmt = (
                select(Post)
                .options(
                    selectinload(Post.images),
                    selectinload(Post.tg_reactions),
                    selectinload(Post.web_reactions),
                    selectinload(Post.poll).selectinload(Poll.options),
                    selectinload(Post.poll).selectinload(Poll.web_votes),
                )
                .where(
                    Post.channel_id == channel_id,
                    Post.is_deleted.is_(False),
                    Post.tg_msg_id.is_not(None),
                )
                .order_by(Post.tg_msg_id.desc())
                .limit(self.overlap_posts)
            )
            overlap_posts = list((await session.execute(overlap_stmt)).scalars().all())
            overlap_post_ids = [int(p.id) for p in overlap_posts]

            if overlap_posts:
                candidate_ids: list[int] = []
                for p in overlap_posts:
                    if p.tg_msg_id is not None:
                        candidate_ids.append(int(p.tg_msg_id))
                    for mid in p.tg_all_msg_ids or []:
                        candidate_ids.append(int(mid))
                start_id = max(1, min(candidate_ids))
            else:
                start_id = max(1, int(channel.last_crawled_msg_id) + 1)

            # 3. Fetch messages in bounded batches of `batch_size` (capped by `max_batches`)
            fetched_msgs: list[Any] = []
            curr_id = start_id
            highest_requested_id = start_id - 1
            known_max_id = max(
                int(channel.last_crawled_msg_id),
                max(
                    (int(p.tg_msg_id) for p in overlap_posts if p.tg_msg_id is not None),
                    default=0,
                ),
            )

            batches_fetched = 0
            while batches_fetched < self.max_batches:
                end_id = curr_id + self.batch_size
                id_range = list(range(curr_id, end_id))
                highest_requested_id = end_id - 1
                batch = await self._fetch_batch_safe(tg_client, chat_id, id_range)
                batches_fetched += 1

                non_empty = [m for m in batch if m is not None and not getattr(m, "empty", False)]
                fetched_msgs.extend(non_empty)

                if not non_empty:
                    if end_id - 1 >= known_max_id:
                        break
                    curr_id = end_id
                    continue

                max_batch_id = max(int(m.id) for m in non_empty)
                if max_batch_id >= known_max_id and (end_id - 1) - max_batch_id > 20:
                    break

                curr_id = end_id

            # 4. Empty-result safety guard: never wipe data if overlap window returned 0 messages!
            if overlap_posts and not fetched_msgs:
                raise ChannelBannedError(
                    f"Overlap reconcile returned 0 messages from ID #{start_id} for channel {chat_id}, "
                    f"but {len(overlap_posts)} existing posts were expected! Aborting to prevent data loss."
                )

            present_msg_ids: set[int] = {int(m.id) for m in fetched_msgs}
            max_seen_id = max(present_msg_ids, default=int(channel.last_crawled_msg_id))

            # 5. Deletion-ratio circuit breaker BEFORE applying any mutations!
            candidate_deleted_posts: list[Post] = []
            for p in overlap_posts:
                post_ids = {int(x) for x in (p.tg_all_msg_ids or [])}
                if p.tg_msg_id is not None:
                    post_ids.add(int(p.tg_msg_id))
                if not post_ids:
                    continue
                if min(post_ids) >= start_id and max(post_ids) <= highest_requested_id:
                    if not (post_ids & present_msg_ids):
                        candidate_deleted_posts.append(p)

            if len(overlap_posts) >= 4 and (len(candidate_deleted_posts) / len(overlap_posts)) > 0.50:
                raise ChannelBannedError(
                    f"Mass-deletion circuit breaker tripped for channel {chat_id}: "
                    f"{len(candidate_deleted_posts)}/{len(overlap_posts)} overlap posts missing! "
                    f"Aborting without deleting any posts."
                )

            # 6. Group fetched messages by existing Post (so multi-photo albums reconcile as a unit!)
            existing_by_tg_id: dict[int, Post] = {}
            for p in overlap_posts:
                if p.tg_msg_id is not None:
                    existing_by_tg_id[int(p.tg_msg_id)] = p
                for mid in p.tg_all_msg_ids or []:
                    existing_by_tg_id[int(mid)] = p

            grouped_existing_msgs: dict[int, tuple[Post, list[Any]]] = {}
            new_msgs: list[Any] = []

            for msg in fetched_msgs:
                mid = int(msg.id)
                existing_post = existing_by_tg_id.get(mid)
                if existing_post is None:
                    existing_post = await find_post_by_channel_tg_msg(session, channel_id, mid)

                if existing_post is None:
                    new_msgs.append(msg)
                    continue

                entry = grouped_existing_msgs.get(existing_post.id)
                if entry is None:
                    grouped_existing_msgs[existing_post.id] = (existing_post, [msg])
                else:
                    entry[1].append(msg)

            updated_post_ids: set[int] = set()
            reaction_changed_ids: set[int] = set()
            poll_changed_ids: set[int] = set()
            deleted_post_ids: set[int] = set()
            exports_dirty = False

            # 7. Reconcile each existing post from its grouped album/single messages
            for existing_post, post_msgs in grouped_existing_msgs.values():
                post_msgs.sort(key=lambda m: int(m.id))
                primary_msg = next(
                    (
                        m
                        for m in post_msgs
                        if existing_post.tg_msg_id is not None
                        and int(m.id) == int(existing_post.tg_msg_id)
                    ),
                    post_msgs[0],
                )
                changed = False

                # Views & forwards: max non-None across album siblings
                view_vals = [int(m.views) for m in post_msgs if getattr(m, "views", None) is not None]
                if view_vals:
                    best_views = max(view_vals)
                    if existing_post.views != best_views:
                        existing_post.views = best_views
                        changed = True

                fwd_vals = [
                    int(m.forwards) for m in post_msgs if getattr(m, "forwards", None) is not None
                ]
                if fwd_vals:
                    best_forwards = max(fwd_vals)
                    if existing_post.forwards != best_forwards:
                        existing_post.forwards = best_forwards
                        changed = True

                # Only overwrite text_html if edit_date actually changed (prevents clobbering rich/tgc HTML)
                edit_dates = [
                    ed
                    for m in post_msgs
                    if (ed := _ensure_utc(getattr(m, "edit_date", None))) is not None
                ]
                latest_edit = max(edit_dates) if edit_dates else None
                edit_date_changed = latest_edit is not None and latest_edit != existing_post.edited_at

                if edit_date_changed:
                    existing_post.edited_at = latest_edit
                    changed = True

                caption_msg = next(
                    (
                        m
                        for m in post_msgs
                        if getattr(m, "text", None) is not None
                        or getattr(m, "caption", None) is not None
                    ),
                    None,
                )
                if caption_msg is not None and (edit_date_changed or existing_post.text_html is None):
                    rendered: str | None = None
                    if self.telegram_service is not None:
                        try:
                            conv = await self.telegram_service._convert_channel_messages(
                                [caption_msg], channel
                            )
                            if conv and conv[0].get("text") is not None:
                                rendered = str(conv[0]["text"])
                        except Exception:
                            logger.debug(
                                "Fallback HTML render for reconciled msg %s",
                                caption_msg.id,
                                exc_info=True,
                            )
                    if rendered is None:
                        raw_t = getattr(caption_msg, "text", None)
                        raw_c = getattr(caption_msg, "caption", None)
                        if raw_t is not None:
                            rendered = _render_entities_to_html(
                                str(raw_t), getattr(caption_msg, "entities", None)
                            )
                        elif raw_c is not None:
                            rendered = _render_entities_to_html(
                                str(raw_c), getattr(caption_msg, "caption_entities", None)
                            )
                    if rendered is not None and rendered != existing_post.text_html:
                        existing_post.text_html = rendered
                        changed = True

                # Reconcile TG reactions safely across album siblings:
                # Prefer primary message reactions; if primary has None/empty while a sibling has non-empty,
                # preserve/use the sibling's reactions. Never let a reaction-less sibling wipe primary reactions!
                primary_reactions = _extract_reactions_list(primary_msg)
                effective_reactions: list[dict[str, Any]] | None = None
                if primary_reactions:
                    effective_reactions = primary_reactions
                else:
                    sibling_non_empty = [
                        r_list
                        for m in post_msgs
                        if m is not primary_msg and (r_list := _extract_reactions_list(m))
                    ]
                    if sibling_non_empty:
                        effective_reactions = sibling_non_empty[0]
                    elif primary_reactions is not None:
                        # Primary explicitly reported empty reaction list and no sibling has reactions
                        effective_reactions = []

                if effective_reactions is not None:
                    existing_map = {r.reaction_key: int(r.count) for r in existing_post.tg_reactions}
                    incoming_map: dict[str, tuple[str | None, str | None, int]] = {}
                    for r in effective_reactions:
                        rkey = make_reaction_key(
                            emoji=r.get("emoji"), custom_emoji_id=r.get("custom_emoji_id")
                        )
                        incoming_map[rkey] = (
                            r.get("emoji"),
                            r.get("custom_emoji_id"),
                            int(r.get("count") or 0),
                        )
                    if {k: v[2] for k, v in incoming_map.items()} != existing_map:
                        await session.execute(
                            delete(TgReaction).where(TgReaction.post_id == existing_post.id)
                        )
                        for rkey, (emoji, cid, cnt) in incoming_map.items():
                            session.add(
                                TgReaction(
                                    post_id=existing_post.id,
                                    reaction_key=rkey,
                                    emoji=emoji,
                                    custom_emoji_id=cid,
                                    count=cnt,
                                )
                            )
                        reaction_changed_ids.add(existing_post.id)
                        changed = True

                # Reconcile poll state from whichever message in the group carries a poll
                poll_msg = next(
                    (m for m in post_msgs if getattr(m, "poll", None) is not None),
                    None,
                )
                poll_dict = _extract_poll_dict(poll_msg) if poll_msg is not None else None
                if poll_dict is not None and existing_post.poll is not None:
                    poll_changed = False
                    if existing_post.poll.is_closed != bool(poll_dict["is_closed"]):
                        existing_post.poll.is_closed = bool(poll_dict["is_closed"])
                        poll_changed = True
                    mtproto_counts = [
                        int(opt["tg_voter_count"]) for opt in (poll_dict.get("options") or [])
                    ]
                    if (
                        sum(mtproto_counts) == 0
                        and not bool(poll_dict["is_closed"])
                        and channel.username
                        and poll_msg is not None
                    ):
                        public_counts = await _fetch_public_poll_counts(
                            channel.username,
                            int(poll_msg.id),
                            option_count=len(existing_post.poll.options),
                            allow_multiple_answers=bool(existing_post.poll.allow_multiple_answers),
                            transport=self._poll_http_transport,
                        )
                        if public_counts is not None and len(public_counts) == len(mtproto_counts):
                            mtproto_counts = public_counts
                    for opt, new_count in zip(
                        poll_dict.get("options") or [], mtproto_counts, strict=False
                    ):
                        opt_idx = int(opt["option_idx"])
                        opt_row = await session.get(PollOption, (existing_post.poll.id, opt_idx))
                        if opt_row is not None and opt_row.tg_voter_count != int(new_count):
                            opt_row.tg_voter_count = int(new_count)
                            poll_changed = True
                    if poll_changed:
                        poll_changed_ids.add(existing_post.id)
                        changed = True

                # Repair incomplete multi-file albums (e.g. split album batches where files were truncated)
                if (
                    self.telegram_service is not None
                    and not existing_post.images
                    and isinstance(existing_post.files, list)
                    and len(post_msgs) > len(existing_post.files)
                ):
                    try:
                        conv_files = await self.telegram_service._convert_channel_messages(
                            post_msgs, channel
                        )
                        repaired_files = [
                            f
                            for raw_p in conv_files
                            for f in (raw_p.get("files") or [])
                            if isinstance(f, dict) and f.get("media_type") != "poll"
                        ]
                        if len(repaired_files) > len(existing_post.files):
                            repaired_files.sort(
                                key=lambda item: (
                                    0 if item.get("tg_msg_id") is not None else 1,
                                    int(item.get("tg_msg_id") or 0),
                                )
                            )
                            existing_post.files = repaired_files
                            changed = True
                    except Exception:
                        logger.debug(
                            "Multi-file album repair skipped for post #%s",
                            existing_post.id,
                            exc_info=True,
                        )

                # Reconcile WebPage link previews on non-photo posts (additions, edits, or removals)
                existing_files_list = (
                    [dict(f) for f in existing_post.files if isinstance(f, dict)]
                    if isinstance(existing_post.files, list)
                    else []
                )
                has_existing_web_page = any(
                    f.get("media_type") == "web_page" for f in existing_files_list
                )
                only_existing_web_page = bool(existing_files_list) and all(
                    f.get("media_type") == "web_page" for f in existing_files_list
                )
                if (
                    self.telegram_service is not None
                    and not existing_post.images
                    and (getattr(primary_msg, "web_page", None) is not None or has_existing_web_page)
                ):
                    epoch_media_dir = self.settings.media_dir / "epochs" / str(channel_id) / "media"
                    url_prefix = f"epochs/{channel_id}"
                    wp_file = await self.telegram_service._extract_fallback_web_page(
                        primary_msg,
                        msg_id=int(primary_msg.id),
                        media_dir=epoch_media_dir,
                        url_prefix=url_prefix,
                        download_client=tg_client,
                    )
                    if wp_file is not None and (not existing_files_list or only_existing_web_page):
                        if existing_files_list != [wp_file]:
                            existing_post.files = [wp_file]
                            changed = True
                        desired_above = bool(
                            getattr(primary_msg, "show_caption_above_media", False)
                        )
                        if existing_post.show_caption_above_media != desired_above:
                            existing_post.show_caption_above_media = desired_above
                            changed = True
                    elif wp_file is None and only_existing_web_page:
                        existing_post.files = None
                        changed = True

                if changed:
                    updated_post_ids.add(existing_post.id)
                    exports_dirty = True

            # 8. Apply confirmed deletions (passed circuit breaker)
            for p in candidate_deleted_posts:
                p.is_deleted = True
                deleted_post_ids.add(p.id)
                exports_dirty = True

            await session.commit()
            session.expire_all()

            # 9. Emit SSE updates: full Post on `post.updated`, dedicated `post.deleted` for deletions
            for pid in sorted(updated_post_ids):
                refreshed = await get_post_by_id(session, pid, include_deleted=False)
                if refreshed is None:
                    continue
                await self._emit_sse(
                    "post.updated",
                    serialize_post(refreshed, api_prefix=self.settings.API_PREFIX),
                )
                if pid in reaction_changed_ids:
                    merged_r = compute_merged_reactions(refreshed)
                    await self._emit_sse(
                        "reaction.updated",
                        {
                            "post_id": refreshed.id,
                            "reactions": [
                                {k: v for k, v in item.items() if k != "reacted"}
                                for item in merged_r
                            ],
                        },
                    )
                if pid in poll_changed_ids and refreshed.poll is not None:
                    merged_p = compute_merged_poll(refreshed.poll)
                    await self._emit_sse(
                        "poll.updated",
                        {
                            "post_id": refreshed.id,
                            "poll": {k: v for k, v in merged_p.items() if k != "my_votes"},
                        },
                    )

            for pid in sorted(deleted_post_ids):
                await self._emit_sse("post.deleted", {"post_id": pid})

            # 10. Ingest newly discovered messages missed during downtime BEFORE advancing last_crawled_msg_id
            new_post_count = 0
            if new_msgs:
                svc = self.telegram_service or TelegramService(
                    session_factory=self.session_factory,
                    settings=self.settings,
                    sse_publish=self.sse_publish,
                    client=tg_client,
                )
                ingested = await svc._ingest_channel_messages(
                    new_msgs,
                    is_edit=False,
                    trigger_prompt=True,
                )
                new_post_count = len(ingested)
                exports_dirty = False

            # Advance last_crawled_msg_id ONLY after new_msgs ingestion has succeeded!
            ch_reload = await get_active_channel(session)
            if ch_reload is not None and max_seen_id > ch_reload.last_crawled_msg_id:
                ch_reload.last_crawled_msg_id = max_seen_id
                await session.commit()

            if exports_dirty:
                await generate_exports(session, self.settings)

            updated_comment_reactions = await self._reconcile_comment_reactions(
                session,
                tg_client=tg_client,
                channel_id=channel_id,
                disc_chat_id=disc_chat_id,
            )

            linked_roots, backfilled_comments, merged_albums = await self._reconcile_discussions(
                session,
                tg_client=tg_client,
                channel_id=channel_id,
                chat_id=chat_id,
                disc_chat_id=disc_chat_id,
                overlap_post_ids=overlap_post_ids,
            )

            return {
                "status": "ok",
                "checked_messages": len(fetched_msgs),
                "updated_posts": len(updated_post_ids),
                "updated_comment_reactions": updated_comment_reactions,
                "linked_discussion_roots": linked_roots,
                "backfilled_comments": backfilled_comments,
                "merged_comment_albums": merged_albums,
                "new_posts": new_post_count,
                "deleted_posts": len(deleted_post_ids),
            }

    async def _reconcile_discussions(
        self,
        session: AsyncSession,
        *,
        tg_client: Any,
        channel_id: int,
        chat_id: int,
        disc_chat_id: int | None,
        overlap_post_ids: list[int],
    ) -> tuple[int, int, int]:
        if self.telegram_service is None or disc_chat_id is None:
            return (0, 0, 0)

        channel = await session.get(Channel, channel_id)
        if channel is None:
            return (0, 0, 0)

        svc = self.telegram_service
        user_reader = svc.user_client or tg_client
        linked_roots = 0
        backfilled_comments = 0
        merged_albums = 0

        # Snapshot plain values up front so subsequent commits never trigger sync lazy-loads
        post_snapshots: list[tuple[int, int | None, list[int], int | None]] = []
        if overlap_post_ids:
            fresh_posts = (
                await session.execute(
                    select(Post)
                    .where(Post.id.in_(overlap_post_ids), Post.is_deleted.is_(False))
                    .order_by(Post.tg_msg_id.desc())
                )
            ).scalars().all()
            for p in fresh_posts:
                post_snapshots.append(
                    (
                        int(p.id),
                        int(p.tg_msg_id) if p.tg_msg_id is not None else None,
                        [int(x) for x in (p.tg_all_msg_ids or [])],
                        int(p.tg_discussion_root_id) if p.tg_discussion_root_id is not None else None,
                    )
                )

        # 1. Resolve missing tg_discussion_root_id on recent posts (e.g. album debounce races)
        for pid, tg_msg_id, all_msg_ids, disc_root_id in post_snapshots:
            if disc_root_id is not None:
                continue
            try:
                root_id = await svc.lookup_discussion_root_id_for_post(
                    chat_id, tg_msg_id=tg_msg_id, all_msg_ids=all_msg_ids
                )
            except Exception:
                root_id = None
            if root_id is None:
                continue
            conflict = (
                await session.execute(
                    select(Post.id).where(
                        Post.channel_id == channel_id,
                        Post.tg_discussion_root_id == root_id,
                    )
                )
            ).scalar_one_or_none()
            if conflict is None:
                p_row = await session.get(Post, pid)
                if p_row is not None and p_row.tg_discussion_root_id is None:
                    p_row.tg_discussion_root_id = root_id
                    await session.commit()
                    linked_roots += 1

        # 2. Catch up any missed discussion replies for recent overlap posts
        if hasattr(user_reader, "get_discussion_replies"):
            for pid, tg_msg_id, all_msg_ids, _disc_root_id in post_snapshots:
                cand_ids: list[int] = []
                for raw_cid in [
                    *(sorted(all_msg_ids)),
                    *([tg_msg_id] if tg_msg_id is not None else []),
                ]:
                    if raw_cid > 0 and raw_cid not in cand_ids:
                        cand_ids.append(raw_cid)

                replies: list[Any] = []
                for cand_id in cand_ids:
                    try:
                        collected: list[Any] = []
                        async for reply_msg in user_reader.get_discussion_replies(
                            chat_id, cand_id, limit=100
                        ):
                            collected.append(reply_msg)
                        replies = collected
                        break
                    except Exception:
                        logger.debug(
                            "get_discussion_replies(%s, %s) failed",
                            chat_id,
                            cand_id,
                            exc_info=True,
                        )
                        continue

                if not replies:
                    continue

                filtered_replies: list[Any] = []
                for m in sorted(replies, key=lambda x: int(getattr(x, "id", 0) or 0)):
                    mid = int(getattr(m, "id", 0) or 0)
                    if mid <= 0 or getattr(m, "service", None):
                        continue
                    ch_obj = await session.get(Channel, channel_id)
                    if ch_obj is not None and svc._extract_autoforward_channel_msg_id(m, ch_obj) is not None:
                        continue
                    from_user = getattr(m, "from_user", None)
                    if from_user is not None:
                        if bool(getattr(from_user, "is_self", False)):
                            continue
                        if svc.bot_id is not None and int(getattr(from_user, "id", 0)) == int(svc.bot_id):
                            continue
                    filtered_replies.append(m)

                if not filtered_replies:
                    continue

                reply_ids = [int(m.id) for m in filtered_replies]
                existing_rows = (
                    await session.execute(
                        select(Comment).where(
                            Comment.channel_id == channel_id,
                            Comment.post_id == pid,
                        )
                    )
                ).scalars().all()
                existing_tg_ids: set[int] = set()
                for c in existing_rows:
                    if c.tg_msg_id is not None:
                        existing_tg_ids.add(int(c.tg_msg_id))
                    if isinstance(c.media, dict):
                        for sub_mid in c.media.get("tg_msg_ids") or []:
                            if isinstance(sub_mid, int):
                                existing_tg_ids.add(sub_mid)

                missing_msgs = [m for m in filtered_replies if int(m.id) not in existing_tg_ids]
                if not missing_msgs:
                    continue

                # Prefer fresh bot-client Message objects so download_media works natively
                if (
                    svc.client is not None
                    and svc.client is not user_reader
                    and hasattr(svc.client, "get_messages")
                ):
                    try:
                        bot_batch = await svc.client.get_messages(
                            disc_chat_id, [int(m.id) for m in missing_msgs]
                        )
                        bot_list = bot_batch if isinstance(bot_batch, list) else [bot_batch]
                        by_bot_id = {
                            int(bm.id): bm
                            for bm in bot_list
                            if bm is not None and not getattr(bm, "empty", False)
                        }
                        missing_msgs = [by_bot_id.get(int(m.id), m) for m in missing_msgs]
                    except Exception:
                        logger.debug("Bot get_messages fallback skipped for %s", reply_ids, exc_info=True)

                # Preserve reply chronological order & group media_group_id siblings
                ordered_groups: list[list[Any]] = []
                group_map: dict[str, list[Any]] = {}
                for m in missing_msgs:
                    mg = getattr(m, "media_group_id", None)
                    if mg is None:
                        ordered_groups.append([m])
                    else:
                        mg_key = str(mg)
                        if mg_key not in group_map:
                            grp: list[Any] = []
                            group_map[mg_key] = grp
                            ordered_groups.append(grp)
                        group_map[mg_key].append(m)

                for grp in ordered_groups:
                    try:
                        ingested_c = await svc._ingest_discussion_messages(
                            grp, fallback_post_id=pid
                        )
                        if ingested_c is not None:
                            backfilled_comments += 1
                    except Exception:
                        logger.exception(
                            "Failed backfilling discussion reply %s for post #%s",
                            [int(getattr(m, "id", 0) or 0) for m in grp],
                            pid,
                        )

        # 3. Backfill & merge historical ungrouped album comments sharing this discussion group
        msg_reader = user_reader if hasattr(user_reader, "get_messages") else svc.client
        if msg_reader is not None and hasattr(msg_reader, "get_messages"):
            unmerged = list(
                (
                    await session.execute(
                        select(Comment)
                        .join(Channel, Channel.id == Comment.channel_id)
                        .where(
                            Channel.tg_discussion_chat_id == disc_chat_id,
                            Comment.source == "telegram",
                            Comment.tg_msg_id.is_not(None),
                            Comment.tg_media_group_id.is_(None),
                            Comment.deleted_at.is_(None),
                            Comment.media.is_not(None),
                        )
                        .order_by(Comment.id.desc())
                    )
                )
                .scalars()
                .all()
            )
            by_author_post: dict[tuple[int, int, int], list[Comment]] = {}
            for c in unmerged:
                if c.channel_id is None or c.tg_author_id is None:
                    continue
                by_author_post.setdefault((c.channel_id, c.post_id, int(c.tg_author_id)), []).append(c)

            candidates: list[Comment] = []
            for bucket in by_author_post.values():
                if len(bucket) < 2:
                    continue
                ordered = sorted(bucket, key=lambda c: (c.created_at, c.id))
                matched_ids: set[int] = set()
                for idx, item in enumerate(ordered):
                    for nxt in ordered[idx + 1 :]:
                        if abs((nxt.created_at - item.created_at).total_seconds()) <= 15:
                            matched_ids.add(item.id)
                            matched_ids.add(nxt.id)
                for item in ordered:
                    if item.id in matched_ids:
                        candidates.append(item)

            if candidates:
                by_tg_msg_id = {int(c.tg_msg_id): c for c in candidates if c.tg_msg_id is not None}
                cand_tg_ids = sorted(by_tg_msg_id)
                fetched_disc_msgs: list[Any] = []
                for idx in range(0, len(cand_tg_ids), self.batch_size):
                    chunk = cand_tg_ids[idx : idx + self.batch_size]
                    try:
                        batch = await msg_reader.get_messages(disc_chat_id, chunk)
                    except Exception:
                        logger.debug(
                            "Historical comment album lookup failed for %s", chunk, exc_info=True
                        )
                        batch = []
                    if isinstance(batch, list):
                        fetched_disc_msgs.extend(batch)
                    elif batch is not None:
                        fetched_disc_msgs.append(batch)

                real_groups: dict[tuple[int, str], list[int]] = {}
                channels_by_id: dict[int, Channel] = {}
                checked_non_album = False
                for m in fetched_disc_msgs:
                    if m is None or getattr(m, "empty", False):
                        continue
                    mid = int(getattr(m, "id", 0) or 0)
                    comment = by_tg_msg_id.get(mid)
                    if comment is None or comment.channel_id is None:
                        continue
                    raw_mg = getattr(m, "media_group_id", None)
                    if raw_mg is None:
                        comment.tg_media_group_id = ""
                        checked_non_album = True
                        continue
                    real_groups.setdefault((int(comment.channel_id), str(raw_mg)), []).append(
                        int(comment.id)
                    )

                if checked_non_album:
                    await session.commit()

                for (ch_id, mg_str), grp_comment_ids in real_groups.items():
                    target_ch = channels_by_id.get(ch_id)
                    if target_ch is None:
                        target_ch = await session.get(Channel, ch_id)
                        if target_ch is not None:
                            channels_by_id[ch_id] = target_ch
                    if target_ch is None:
                        continue
                    grp_comments = list(
                        (
                            await session.execute(
                                select(Comment).where(
                                    Comment.id.in_(grp_comment_ids),
                                    Comment.deleted_at.is_(None),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    # Also include any already-tagged comment owning (ch_id, mg_str)
                    existing_owner = (
                        await session.execute(
                            select(Comment).where(
                                Comment.channel_id == ch_id,
                                Comment.tg_media_group_id == mg_str,
                                Comment.deleted_at.is_(None),
                            )
                        )
                    ).scalar_one_or_none()
                    full_grp = list(grp_comments)
                    if existing_owner is not None and all(c.id != existing_owner.id for c in full_grp):
                        full_grp.append(existing_owner)
                    if not full_grp:
                        continue
                    if len(full_grp) >= 2:
                        await svc.merge_comment_group_rows(
                            session, target_ch, full_grp, tg_media_group_id=mg_str
                        )
                        merged_albums += 1
                    else:
                        full_grp[0].tg_media_group_id = mg_str
                        await session.commit()

        return (linked_roots, backfilled_comments, merged_albums)

    async def _reconcile_comment_reactions(
        self,
        session: AsyncSession,
        *,
        tg_client: Any,
        channel_id: int,
        disc_chat_id: int | None,
    ) -> int:
        if disc_chat_id is None or not hasattr(tg_client, "get_messages"):
            return 0

        recent_comments = list(
            (
                await session.execute(
                    select(Comment)
                    .options(selectinload(Comment.tg_reactions))
                    .join(Post, Post.id == Comment.post_id)
                    .where(
                        Comment.channel_id == channel_id,
                        Comment.tg_msg_id.is_not(None),
                        Comment.deleted_at.is_(None),
                        Post.is_deleted.is_(False),
                    )
                    .order_by(Comment.tg_msg_id.desc())
                    .limit(self.overlap_posts)
                )
            )
            .scalars()
            .all()
        )
        if not recent_comments:
            return 0

        by_tg_id = {int(c.tg_msg_id): c for c in recent_comments if c.tg_msg_id is not None}
        tg_ids = sorted(by_tg_id)
        is_user_client = (
            self.telegram_service is not None
            and tg_client is self.telegram_service.user_client
        )

        fetched_msgs: list[Any] = []
        for idx in range(0, len(tg_ids), self.batch_size):
            chunk = tg_ids[idx : idx + self.batch_size]
            try:
                batch = await tg_client.get_messages(disc_chat_id, chunk)
            except Exception:
                logger.debug(
                    "Discussion reaction reconcile skipped for chat %s batch %s",
                    disc_chat_id,
                    chunk,
                    exc_info=True,
                )
                return 0
            if isinstance(batch, list):
                fetched_msgs.extend(batch)
            elif batch is not None:
                fetched_msgs.append(batch)

        changed_comment_ids: list[int] = []
        for msg in fetched_msgs:
            if msg is None or getattr(msg, "empty", False):
                continue
            mid = getattr(msg, "id", None)
            if mid is None:
                continue
            comment = by_tg_id.get(int(mid))
            if comment is None:
                continue

            extracted = _extract_reactions_list(msg)
            if extracted is None:
                if not is_user_client:
                    continue
                extracted = []

            existing_map = {r.reaction_key: int(r.count) for r in comment.tg_reactions}
            incoming_map: dict[str, tuple[str | None, str | None, int]] = {}
            for r in extracted:
                rkey = make_reaction_key(
                    emoji=r.get("emoji"), custom_emoji_id=r.get("custom_emoji_id")
                )
                incoming_map[rkey] = (
                    r.get("emoji"),
                    r.get("custom_emoji_id"),
                    int(r.get("count") or 0),
                )
            if {k: v[2] for k, v in incoming_map.items()} == existing_map:
                continue

            await session.execute(
                delete(CommentTgReaction).where(CommentTgReaction.comment_id == comment.id)
            )
            for rkey, (emoji, cid, cnt) in incoming_map.items():
                session.add(
                    CommentTgReaction(
                        comment_id=comment.id,
                        reaction_key=rkey,
                        emoji=emoji,
                        custom_emoji_id=cid,
                        count=cnt,
                    )
                )
            changed_comment_ids.append(comment.id)

        if not changed_comment_ids:
            return 0

        await session.commit()
        session.expire_all()

        for cid in changed_comment_ids:
            refreshed = (
                await session.execute(
                    select(Comment)
                    .options(
                        selectinload(Comment.tg_reactions),
                        selectinload(Comment.web_reactions),
                    )
                    .where(Comment.id == cid, Comment.deleted_at.is_(None))
                )
            ).scalar_one_or_none()
            if refreshed is None:
                continue
            merged = compute_merged_comment_reactions(refreshed)
            public_reactions = [
                {k: v for k, v in item.items() if k != "reacted"} for item in merged
            ]
            await self._emit_sse(
                "comment.reaction.updated",
                {
                    "post_id": refreshed.post_id,
                    "comment_id": refreshed.id,
                    "reactions": public_reactions,
                },
            )

        return len(changed_comment_ids)
