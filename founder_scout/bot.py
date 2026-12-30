"""Discord bot that posts founder profiles and answers slash commands."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import tasks

from .outreach import Outreacher, Result
from .scout import Founder, Scout, Settings, Store

log = logging.getLogger("founder-scout")

EMAIL_BADGE = {"personal": "personal", "generic": "company inbox", "other": "listed"}


def embed_for(f: Founder) -> discord.Embed:
    title = f"{f.name} — {f.role or 'Founder'}" + (f" @ {f.company}" if f.company else "")
    color = 0x2ECC71 if f.email_type == "personal" else 0x3498DB if f.email else 0x95A5A6
    e = discord.Embed(title=title[:256], url=f.source_url or None, description=(f.bio or f.company_description)[:1000] or None, color=color)
    if f.email:
        e.add_field(name=f"Email ({EMAIL_BADGE.get(f.email_type, 'listed')})", value=f"`{f.email}`\n[source]({f.email_source})", inline=False)
    else:
        e.add_field(name="Email", value="not publicly listed", inline=False)
    if f.location:
        e.add_field(name="Location", value=f.location[:100], inline=True)
    if f.company and f.company_description and f.bio:
        e.add_field(name="Company", value=f.company_description[:300], inline=False)
    links = [f"[{label}]({url})" for label, url in (("Website", f.company_website), ("LinkedIn", f.linkedin), ("X", f.twitter), ("Personal", f.personal_website)) if url]
    if links:
        e.add_field(name="Links", value=" · ".join(links), inline=False)
    kind = {"department_head": "department head · referral", "employee": "employee · referral"}.get(f.kind, "founder")
    e.set_footer(text=f"#{f.id or '?'} · {kind} · via {f.found_via} · {f.found_at[:10]}")
    return e


DECISION_LABEL = {
    "queued": ("scheduled", 0x2ECC71), "preview": ("preview, not sent", 0x3498DB), "draft_requested": ("saved as draft", 0xF1C40F),
    "missing_evidence": ("draft: address not verified", 0xF1C40F), "auto_send_off": ("draft: auto-send off", 0xF1C40F),
    "cancelled": ("cancelled, not sent", 0x95A5A6), "already_contacted": ("already contacted", 0x95A5A6), "skipped": ("skipped", 0x95A5A6), "error": ("error", 0xE74C3C),
    "key_rejected": ("model key rejected; outreach waits, founder kept pending", 0xE74C3C),
    "limit_reached": ("model usage limit reached; outreach waits, founder kept pending", 0xF1C40F),
}


def outreach_embed(r: Result, full: bool = False) -> discord.Embed:
    label, color = DECISION_LABEL.get(r.decision, (r.decision, 0x95A5A6))
    f = r.founder
    track = r.track.replace("_", " ").capitalize()
    if f.kind in ("department_head", "employee"):
        track += " · referral"
    e = discord.Embed(title=f"✉ {f.name} — {f.company or f.role}"[:256], url=r.url or None, color=color,
                      description=(r.subject and f"**{r.subject}**") or None)
    if r.send_at and r.tz:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        label += f" · {datetime.fromisoformat(r.send_at).astimezone(ZoneInfo(r.tz)):%a %d %b %H:%M} ({r.tz.split('/')[-1].replace('_', ' ')})"
    e.add_field(name="Status", value=label, inline=True)
    e.add_field(name="Track", value=track, inline=True)
    e.add_field(name="Fit", value=(", ".join(r.projects) if r.projects else "curiosity fallback") if r.fit else "—", inline=True)
    if r.reason:
        e.add_field(name="Why them" if r.subject else "Reason", value=r.reason[:1000], inline=False)
    if full and r.body:
        e.add_field(name="Email", value=r.body[:1024], inline=False)
    e.set_footer(text=f"#{f.id} · {f.email}")
    return e


def _allowed_user_ids() -> frozenset[int]:
    raw = os.environ.get("DISCORD_ALLOWED_USER_IDS", "")
    return frozenset(int(part) for part in raw.replace(",", " ").split() if part.isdigit())


class GatedCommandTree(app_commands.CommandTree):
    """Slash commands send email from the owner's mailbox and export the contact
    database, so they only run in the configured channel and, when
    DISCORD_ALLOWED_USER_IDS is set, only for those Discord users."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        client = interaction.client
        allowed_users = getattr(client, "allowed_user_ids", frozenset())
        in_channel = interaction.channel_id == getattr(client, "channel_id", None)
        in_guild = getattr(client, "guild_id", None) in (None, interaction.guild_id)
        allowed = in_channel and in_guild and (not allowed_users or interaction.user.id in allowed_users)
        if not allowed:
            log.warning("refused /%s from user %s in channel %s", interaction.command and interaction.command.name, interaction.user.id, interaction.channel_id)
            await interaction.response.send_message("This command is not available here.", ephemeral=True)
        return allowed


class ConfirmSend(discord.ui.View):
    """Send / Cancel buttons under an LLM-drafted email. Only the requesting user can press them."""

    def __init__(self, owner_id: int):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.approved = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Send", style=discord.ButtonStyle.danger)
    async def send(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.approved = True
        await interaction.response.edit_message(content="Confirmed; queueing.", view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Cancelled; nothing was sent.", view=None)
        self.stop()


async def send_embeds(channel: discord.abc.Messageable, embeds: list[discord.Embed]) -> None:
    """Discord allows 10 embeds and 6000 embed characters per message."""
    batch: list[discord.Embed] = []
    for e in embeds:
        if batch and (len(batch) == 10 or sum(len(b) for b in batch) + len(e) > 6000):
            await channel.send(embeds=batch)
            batch = []
        batch.append(e)
    if batch:
        await channel.send(embeds=batch)


class FounderBot(discord.Client):
    def __init__(self, settings: Settings, channel_id: int, guild_id: int | None, interval: int):
        super().__init__(intents=discord.Intents.default())
        self.tree = GatedCommandTree(self)
        self.allowed_user_ids = _allowed_user_ids()
        self.store = Store(settings.db_path)
        self.scout = Scout(settings, self.store, log=log.info)
        self.channel_id = channel_id
        self.guild_id = guild_id
        self.interval = interval
        self.lock = asyncio.Lock()  # one scouting run at a time keeps credit use predictable
        # Pause state lives in the database so it survives restarts.
        self.auto_enabled = interval > 0 and self.store.get("auto_enabled", "true") == "true"
        self.outreach = Outreacher(self.store, self.scout, log=log.info)
        # Persistent like auto_enabled: after each automatic run, draft emails for new founders
        # and queue them in morning send slots. Off unless someone turns it on.
        self.outreach_auto = self.store.get("outreach_auto", "false") == "true"
        # Scouting costs Firecrawl credits; outreach sends at most daily_limit a day. Automatic runs
        # pass over a region while this many of its addresses already wait for an email. 0 scouts regardless.
        self.backlog_limit = int(os.environ.get("SCOUT_BACKLOG_LIMIT", "200"))
        self.retry_task: asyncio.Task | None = None
        self._register()

    async def setup_hook(self) -> None:
        if self.guild_id:
            await self._sync_guild(discord.Object(id=self.guild_id))
        if self.interval > 0:
            self.auto_loop.change_interval(minutes=self.interval)
            self.auto_loop.start()

    async def on_ready(self) -> None:
        log.info("logged in as %s; posting to channel %s; servers: %s", self.user, self.channel_id, [g.name for g in self.guilds])
        if not self.guilds:
            log.warning("bot is in no server yet; invite it with https://discord.com/oauth2/authorize?client_id=%s&scope=bot+applications.commands&permissions=117760", self.user.id)
        for g in self.guilds:
            await self._sync_guild(g)
        self.schedule_limit_retry()  # a usage limit hit before a restart still gets its retry

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("joined server %s", guild.name)
        await self._sync_guild(guild)
        if self.auto_enabled and guild.get_channel(self.channel_id):
            self.auto_loop.restart()  # first post right away instead of waiting a full interval

    async def _sync_guild(self, guild: discord.abc.Snowflake) -> None:
        """Guild-scoped commands appear instantly; global ones can take an hour."""
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)

    async def close(self) -> None:
        await self.scout.close()
        await super().close()

    async def post(self, channel: discord.abc.Messageable, founders: list[Founder]) -> None:
        await send_embeds(channel, [embed_for(f) for f in founders])

    async def scout_and_post(self, channel: discord.abc.Messageable, topic: str | None, region: str | None, pages: int | None) -> list[Founder]:
        async with self.lock:
            founders = await self.scout.run(topic, region, pages)
        # Profiles with emails first, personal emails before company inboxes.
        founders.sort(key=lambda f: {"personal": 0, "generic": 1, "other": 2}.get(f.email_type, 3))
        await self.post(channel, founders)
        return founders

    async def outreach_and_post(self, channel: discord.abc.Messageable, founders: list[Founder] | None = None, limit: int | None = None) -> list[Result]:
        """Draft emails for founders (the given ones, or the pending backlog) into the tracker for review."""
        async with self.lock:
            if founders is None:
                results = await self.outreach.run(limit)
            else:
                ids = {f.id for f in founders}
                todo = [f for f in self.outreach.pending(500) if f.id in ids]
                results = [r for r in [await self.outreach.process(f) for f in todo] if r.decision != "deferred"]
        await send_embeds(channel, [outreach_embed(r) for r in results])
        if founders is None:
            self.schedule_limit_retry()
        return results

    def schedule_limit_retry(self) -> None:
        """After a model usage limit, run the pending backlog again a minute after it resets."""
        until = self.outreach.paused_until()
        if not until or not self.outreach_auto or (self.retry_task and not self.retry_task.done()):
            return

        async def retry() -> None:
            await asyncio.sleep((until - datetime.now(timezone.utc)).total_seconds() + 60)
            log.info("model usage limit reset; retrying pending outreach")
            try:
                channel = self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)
                await self.outreach_and_post(channel)
            except Exception:
                log.exception("outreach retry after usage limit failed")

        log.info("model usage limit hit; retrying outreach after %s", until.isoformat())
        self.retry_task = asyncio.create_task(retry())

    @tasks.loop(minutes=60)
    async def auto_loop(self) -> None:
        if not self.auto_enabled:
            return
        try:
            channel = self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)
            backlog = self.outreach.backlog() if self.outreach_auto else {}
            full = {r for r, n in backlog.items() if 0 < self.backlog_limit <= n}
            target = self.scout.next_target(full)
            log.info("waiting for outreach: %s (SCOUT_BACKLOG_LIMIT=%s per region)", dict(backlog), self.backlog_limit)
            if target:
                await self.scout_and_post(channel, *target, None)
            else:
                log.info("scouting skipped: every region is at its limit")
            # Work through every founder not yet emailed, so a restart never strands a run's founders.
            if self.outreach_auto and self.outreach.pending(1):
                await self.outreach_and_post(channel)
        except discord.Forbidden:
            log.warning("no access to channel %s; is the bot invited to that server?", self.channel_id)
        except Exception:
            log.exception("automatic run failed")

    @auto_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.wait_until_ready()

    def _register(self) -> None:
        tree = self.tree

        @tree.command(description="Find founders now, e.g. topic='AI agents' region='Berlin'")
        @app_commands.describe(topic="Sector or keywords", region="City or country (optional)", pages="Pages to scrape, 1-20 (about 5 credits each)")
        async def scout(inter: discord.Interaction, topic: str, region: str | None = None, pages: app_commands.Range[int, 1, 20] | None = None):
            await inter.response.defer(thinking=True)
            if self.lock.locked():
                await inter.followup.send("A scouting run is in progress; this one starts when it finishes.")
            try:
                found = await self.scout_and_post(inter.channel, topic, region, pages)
            except Exception as e:
                log.exception("scout failed")
                await inter.followup.send(f"Scouting failed: {e}")
                return
            n_mail = sum(1 for f in found if f.email)
            await inter.followup.send(f"Done: {len(found)} new founders for **{topic}**{f' in {region}' if region else ''}, {n_mail} with a public email.")

        @tree.command(description="Search founders already collected")
        @app_commands.describe(text="Name, company, location, or keyword", with_email="Only show founders with an email")
        async def founders(inter: discord.Interaction, text: str = "", with_email: bool = False, limit: app_commands.Range[int, 1, 30] = 10):
            rows = self.store.search(text, limit, with_email)
            if not rows:
                await inter.response.send_message("No matches.", ephemeral=True)
                return
            await inter.response.send_message(embeds=[embed_for(f) for f in rows[:10]])
            for i in range(10, len(rows), 10):
                await inter.followup.send(embeds=[embed_for(f) for f in rows[i:i + 10]])

        @tree.command(description="Download every collected founder as CSV")
        async def export(inter: discord.Interaction):
            rows = self.store.all()
            buf = io.StringIO()
            fields = [k for k in Founder.__dataclass_fields__]
            w = csv.DictWriter(buf, fieldnames=fields)
            w.writeheader()
            for f in rows:
                w.writerow(f.__dict__)
            await inter.response.send_message(f"{len(rows)} founders", file=discord.File(io.BytesIO(buf.getvalue().encode()), "founders.csv"), ephemeral=True)

        @tree.command(description="Database totals")
        async def stats(inter: discord.Interaction):
            s = self.store.stats()
            auto = f"every {self.interval} min" if self.auto_enabled and self.interval else "off"
            await inter.response.send_message(
                f"Founders: **{s['founders']}** · with email: **{s['with_email']}** (personal: {s['personal_email']}) · pages scraped: {s['pages_scraped']} · auto-scout: {auto}\n"
                f"Outreach: {self.outreach.scheduled_today()}/{self.outreach.daily_limit} booked today (UTC), sent in recipients' 08:00-11:00 weekday mornings · auto-outreach: {'on' if self.outreach_auto else 'off'}"
            )

        @tree.command(name="outreach_preview", description="Draft the outreach email for one founder (#id from the card footer); sends nothing")
        async def outreach_preview(inter: discord.Interaction, founder_id: int):
            f = self.outreach.founder(founder_id)
            if not f or not f.email:
                await inter.response.send_message("No founder with that id and a public email.", ephemeral=True)
                return
            await inter.response.defer(thinking=True, ephemeral=True)
            r = await self.outreach.process(f, dry_run=True)
            await inter.followup.send(embed=outreach_embed(r, full=True), ephemeral=True)

        @tree.command(name="outreach_send", description="Draft the email for one founder (#id) and send it after you confirm")
        async def outreach_send(inter: discord.Interaction, founder_id: int):
            f = self.outreach.founder(founder_id)
            if not f or not f.email:
                await inter.response.send_message("No founder with that id and a public email.", ephemeral=True)
                return
            await inter.response.defer(thinking=True)

            async def confirm(draft: Result) -> bool:
                view = ConfirmSend(inter.user.id)
                await inter.followup.send("Review this draft. Nothing is sent until you press **Send**.",
                                          embed=outreach_embed(draft, full=True), view=view, ephemeral=True)
                await view.wait()
                return view.approved

            async with self.lock:
                r = await self.outreach.process(f, confirm=confirm)
            await inter.followup.send(embed=outreach_embed(r, full=True))

        @tree.command(name="outreach_run", description="Draft emails for pending founders into the tracker for review; sends nothing")
        async def outreach_run(inter: discord.Interaction, count: app_commands.Range[int, 1, 20] = 5):
            await inter.response.defer(thinking=True)
            results = await self.outreach_and_post(inter.channel, None, count)
            drafted = sum(r.decision not in ("skipped", "error") for r in results)
            await inter.followup.send(f"Outreach: {drafted} drafted for review in the tracker, {len(results) - drafted} skipped or failed. Nothing was sent.")

        @tree.command(name="outreach_auto", description="Draft and schedule emails for new founders after each scouting run")
        async def outreach_auto(inter: discord.Interaction, enabled: bool):
            self.outreach_auto = enabled
            self.store.set("outreach_auto", "true" if enabled else "false")
            await inter.response.send_message(f"Automatic outreach drafts {'on' if enabled else 'off'}. Drafts wait in the tracker for review; nothing is sent automatically.")

        @tree.command(name="autoscout", description="Turn automatic scouting on or off")
        async def autoscout(inter: discord.Interaction, enabled: bool):
            self.auto_enabled = enabled
            self.store.set("auto_enabled", "true" if enabled else "false")
            if enabled and not self.auto_loop.is_running():
                self.interval = self.interval or 60
                self.auto_loop.change_interval(minutes=self.interval)
                self.auto_loop.start()
            await inter.response.send_message(f"Auto-scout {'on' if enabled else 'off'}.")


def run() -> None:
    token = os.environ.get("DISCORD_TOKEN")
    channel = os.environ.get("DISCORD_CHANNEL_ID")
    if not token or not channel:
        raise SystemExit("Set DISCORD_TOKEN and DISCORD_CHANNEL_ID in .env")
    guild = os.environ.get("DISCORD_GUILD_ID")
    bot = FounderBot(Settings.from_env(), int(channel), int(guild) if guild else None, int(os.environ.get("AUTO_INTERVAL_MINUTES", "60")))
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    bot.run(token, log_handler=None)
