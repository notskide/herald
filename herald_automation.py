import asyncio
import json
import os
import re
import time
import uuid
import random
from collections import defaultdict, deque
from datetime import datetime, timezone

import discord
import chess
from discord import app_commands

DATA_FILE = "herald_data.json"
DATA = {"guilds": {}, "scheduled": []}
SUPER_USERS = set()
SPAM_WINDOWS = defaultdict(deque)
MESSAGE_REPEAT_WINDOWS = defaultdict(deque)
MESSAGE_REPEAT_COOLDOWNS = {}
SPAM_COOLDOWNS = {}
ALLOWED_MENTIONS = discord.AllowedMentions(users=True, roles=False, everyone=False)


def load_data():
    global DATA
    if not os.path.exists(DATA_FILE):
        DATA = {"guilds": {}, "scheduled": []}
        return
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as file:
            loaded = json.load(file)
        DATA = loaded if isinstance(loaded, dict) else {"guilds": {}, "scheduled": []}
        DATA.setdefault("guilds", {})
        DATA.setdefault("scheduled", [])
    except (OSError, json.JSONDecodeError):
        DATA = {"guilds": {}, "scheduled": []}


def save_data():
    temporary = DATA_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(DATA, file, indent=2, ensure_ascii=False)
    os.replace(temporary, DATA_FILE)


def guild_config(guild_id):
    config = DATA.setdefault("guilds", {}).setdefault(str(guild_id), {})
    config.setdefault("permissions", {})
    config.setdefault("audit_log", [])
    config.setdefault("automations", [])
    config.setdefault("anti_spam", {"enabled": False, "channel_id": None, "threshold": 6, "window_seconds": 7})
    config.setdefault("inactivity", {"enabled": False, "channel_id": None, "days": 14, "notified": []})
    config.setdefault("last_activity", {})
    return config


def is_owner(guild, user):
    return bool(guild and user and guild.owner_id == user.id)


def is_superuser(user):
    return bool(user and user.id in SUPER_USERS)


def has_access(guild, user, scope):
    if not guild or not user:
        return False
    if is_owner(guild, user) or is_superuser(user) or getattr(getattr(user, "guild_permissions", None), "administrator", False):
        return True
    permissions = guild_config(guild.id).get("permissions", {})
    granted = set(permissions.get(str(user.id), []))
    return "admin" in granted or scope in granted


def has_automation_access(guild, user):
    if not guild or not user:
        return False
    if is_owner(guild, user) or is_superuser(user):
        return True
    granted = set(guild_config(guild.id).get("permissions", {}).get(str(user.id), []))
    return "automation" in granted


def can_manage(guild, user):
    return has_access(guild, user, "admin")


def audit_event(guild_id, actor_id, event, details):
    config = guild_config(guild_id)
    entries = config.setdefault("audit_log", [])
    entries.append({
        "timestamp": int(time.time()),
        "actor_id": int(actor_id) if actor_id is not None else 0,
        "event": str(event)[:60],
        "details": str(details).replace("@everyone", "@ everyone").replace("@here", "@ here")[:180],
    })
    config["audit_log"] = entries[-100:]
    save_data()


def grant_permission(guild_id, user_id, scope, actor_id=None):
    config = guild_config(guild_id)
    entries = config["permissions"].setdefault(str(user_id), [])
    if scope not in entries:
        entries.append(scope)
    audit_event(guild_id, actor_id if actor_id is not None else user_id, "permission_granted", f"member {user_id} received {scope}")


def revoke_permission(guild_id, user_id, scope, actor_id=None):
    config = guild_config(guild_id)
    entries = config["permissions"].get(str(user_id), [])
    if scope in entries:
        entries.remove(scope)
    if not entries:
        config["permissions"].pop(str(user_id), None)
    audit_event(guild_id, actor_id if actor_id is not None else user_id, "permission_revoked", f"member {user_id} lost {scope}")


def get_automation(guild, automation_id):
    return next((item for item in guild_config(guild.id)["automations"] if item.get("id") == automation_id), None)


def find_role(guild, value):
    raw = str(value or "").strip()
    mention = re.search(r"<@&(\d+)>", raw)
    id_match = mention or re.search(r"(?<!\d)(\d{15,22})(?!\d)", raw)
    role = guild.get_role(int(id_match.group(1))) if id_match else None
    normalized = re.sub(r"<@&\d+>", "", raw)
    normalized = re.sub(r"^@+", "", normalized).strip().casefold()
    if role is None and normalized:
        role = discord.utils.find(lambda item: item.name.casefold() == normalized, guild.roles)
    if role is None or role.is_default() or role.managed:
        raise ValueError(f"could not find a usable role for {raw[:80]}")
    me = guild.me
    if me is None or not me.guild_permissions.manage_roles:
        raise ValueError("Herald needs the Manage Roles permission.")
    if role >= me.top_role:
        raise ValueError(f"Herald's highest role must be above {role.name}.")
    return role


def find_text_channel(guild, value):
    raw = str(value or "").strip()
    match = re.search(r"<#(\d+)>", raw)
    channel = guild.get_channel(int(match.group(1))) if match else None
    if channel is None and raw.isdigit():
        channel = guild.get_channel(int(raw))
    if channel is None:
        channel = discord.utils.find(
            lambda item: isinstance(item, (discord.TextChannel, discord.Thread))
            and item.name.casefold() == raw.casefold(),
            guild.channels,
        )
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        raise ValueError(f"could not find a text channel for {raw[:80]}")
    permissions = channel.permissions_for(guild.me)
    if not permissions.send_messages:
        raise ValueError(f"Herald cannot send messages in #{channel.name}.")
    return channel


def validate_plan(guild, incoming):
    if not isinstance(incoming, dict):
        raise ValueError("the automation planner did not return a valid object")
    trigger = str(incoming.get("trigger", "")).strip().lower()
    if trigger not in ("member_join", "member_leave", "message_contains", "message_repeat", "message_sent"):
        raise ValueError("supported triggers are member joins, member leaves, matching messages, repeated messages, and messages from a selected member")
    condition = str(incoming.get("condition", "")).strip()[:120]
    if trigger == "message_contains" and not condition:
        raise ValueError("a message trigger needs a keyword or phrase")
    repeat_count = max(2, min(30, int(incoming.get("repeat_count", 5))))
    window_seconds = max(2, min(300, int(incoming.get("window_seconds", 10))))
    if trigger == "message_repeat" and condition:
        raise ValueError("repeated-message triggers detect identical messages; leave condition empty")
    target_user_id = None
    duration_seconds = None
    if trigger == "message_sent":
        try:
            target_user_id = int(incoming.get("target_user_id", 0))
        except (TypeError, ValueError):
            target_user_id = 0
        target = guild.get_member(target_user_id) if target_user_id else None
        if target is None or target.bot or target.id == guild.owner_id:
            raise ValueError("mention a normal server member so Herald can identify the exact person.")
        try:
            duration_seconds = max(60, min(86400, int(incoming.get("duration_seconds", 600))))
        except (TypeError, ValueError):
            duration_seconds = 600
    actions = incoming.get("actions")
    if not isinstance(actions, list) or not 1 <= len(actions) <= 4:
        raise ValueError("an automation needs between 1 and 4 actions")
    clean_actions = []
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("one of the actions was malformed")
        action_type = str(action.get("type", "")).strip().lower()
        if action_type == "add_role":
            if trigger != "member_join":
                raise ValueError("role assignment is only supported when a member joins")
            role = find_role(guild, action.get("role") or action.get("role_id"))
            clean_actions.append({
                "type": "add_role",
                "role_id": role.id,
                "apply_to_existing": bool(action.get("apply_to_existing", False)),
            })
        elif action_type == "send_message":
            channel = find_text_channel(guild, action.get("channel") or action.get("channel_id"))
            message = str(action.get("message", "")).strip()
            if not message or len(message) > 1700:
                raise ValueError("message actions must contain 1–1700 characters")
            if "@everyone" in message or "@here" in message:
                raise ValueError("mass mentions are not allowed in automations")
            clean_actions.append({
                "type": "send_message",
                "channel_id": channel.id,
                "message": message,
                "mention_member": bool(action.get("mention_member", False)),
            })
        elif action_type == "delete_message":
            if trigger != "message_sent":
                raise ValueError("message deletion requires a selected-member message trigger")
            me = guild.me
            if me is None or not me.guild_permissions.manage_messages:
                raise ValueError("Herald needs the Manage Messages permission to delete messages.")
            clean_actions.append({"type": "delete_message"})
        elif action_type == "send_dm":
            recipient = str(action.get("recipient", "server_owner")).strip()
            if recipient.casefold() not in ("server_owner", "owner", "member") and not recipient.isdigit():
                raise ValueError("DM recipients must be the server owner, the triggering member, or a user ID")
            message_text = str(action.get("message", "")).strip()
            if not message_text or len(message_text) > 1700:
                raise ValueError("DM actions must contain 1–1700 characters")
            clean_actions.append({"type": "send_dm", "recipient": "server_owner" if recipient.casefold() in ("server_owner", "owner") else recipient, "message": message_text})
        else:
            raise ValueError("supported actions are role assignment, channel messages, direct messages, and selected-message deletion")
    name = re.sub(r"\s+", " ", str(incoming.get("name", "custom automation"))).strip()[:70]
    result = {"name": name or "custom automation", "trigger": trigger, "condition": condition, "actions": clean_actions}
    if trigger == "message_repeat":
        result["repeat_count"] = repeat_count
        result["window_seconds"] = window_seconds
    if trigger == "message_sent":
        result["target_user_id"] = target_user_id
        result["duration_seconds"] = duration_seconds
    return result


async def plan_from_request(guild, request_text, generate_ai_response):
    direct_role_request = re.search(
        r"\bnew\s+member\s+role\s+(?:<@&(\d+)>|(\d{15,22}))\b",
        request_text,
        re.IGNORECASE,
    )
    if direct_role_request:
        role_id = direct_role_request.group(1) or direct_role_request.group(2)
        return validate_plan(guild, {
            "name": "assign role to new members",
            "trigger": "member_join",
            "actions": [{"type": "add_role", "role_id": role_id}],
        })
    roles = [{"name": role.name, "id": role.id} for role in guild.roles if not role.is_default() and not role.managed]
    channels = [{"name": channel.name, "id": channel.id} for channel in guild.text_channels]
    system = (
        "You translate a server owner's request into one safe Discord automation plan. "
        "Return exactly one JSON object, with no markdown. Allowed keys: name, trigger, condition, actions, target_user_id, duration_seconds, repeat_count, window_seconds. "
        "Allowed triggers: member_join, member_leave, message_contains, message_repeat, message_sent. "
        "For message_repeat, set repeat_count (2-30) and window_seconds (2-300); it detects identical messages from the same member. "
        "For message_sent, set target_user_id to the ID of one listed member and duration_seconds to the requested duration in seconds (60-86400). It runs for that duration and matches only that member's messages. "
        "Allowed actions: {type:add_role, role:<role name or id>, apply_to_existing:<boolean>}, "
        "{type:send_message, channel:<text channel name or id>, message:<text>, mention_member:<boolean>}, "
        "and {type:send_dm, recipient:server_owner|member|<user ID>, message:<text>}, or {type:delete_message}. "
        "Use delete_message to remove each matching message. Use send_dm with recipient server_owner to privately alert the owner. "
        "Message placeholders: {member}, {message}, {channel}, {guild}. "
        "For a request that says to give a role to new members AND also to existing members who lack it, "
        "use one add_role action with apply_to_existing=true. This means Herald must backfill the role "
        "to current non-bot members who do not already have it, as well as assign it to future joins. "
        "Do not ignore the existing-member part of the request."
        "Use only the roles and channels listed in the server inventory. Never invent IDs. "
        "Use {member} as the placeholder for the member mention. When naming a channel inside message text, use its exact <#ID> mention from the inventory. Do not include @everyone or @here. "
        "Never invent capabilities outside the allowed action list. Do not create permission changes or code-execution actions. "
        "If the request cannot be represented by the allowed schema, return {\"error\":\"unsupported request\"}. "
        "For a request like 'new member role ROLE_ID' or 'when a new member joins, give them role ROLE_ID', " 
        "create a member_join trigger with an add_role action using that exact role ID from the inventory. " 
        "A welcome/verification request should usually add the requested role and send a short welcome message "
        "to the requested channel, with verification instructions included in the message."
    )
    user = (
        f"Server roles: {json.dumps(roles, ensure_ascii=False)}\n"
        f"Server text channels: {json.dumps(channels, ensure_ascii=False)}\n"
        f"Server members: {json.dumps([{'name': member.display_name, 'username': member.name, 'id': member.id} for member in guild.members if not member.bot][:500], ensure_ascii=False)}\n"
        f"Owner request: {request_text[:2500]}"
    )
    response, failed = await generate_ai_response([
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ])
    if failed or not response or response == "brb wifi acting up":
        detail = str(response or "").strip()
        if detail and detail != "brb wifi acting up":
            raise ValueError(f"the AI planner request failed: {detail[:500]}")
        raise ValueError("the AI planner returned no usable response. Check the Trelisq API key, model availability, network connection, and provider logs.")
    cleaned = response.strip()
    if cleaned.startswith(chr(96) * 3):
        cleaned = cleaned.strip(chr(96)).strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        excerpt = re.sub(r"\s+", " ", cleaned)[:350]
        detail = f" Planner response: {excerpt}" if excerpt else " Planner response was empty."
        raise ValueError("the AI planner did not return a JSON automation plan." + detail)
    try:
        incoming = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError as exc:
        excerpt = re.sub(r"\s+", " ", cleaned[start:end + 1])[:350]
        raise ValueError(
            f"the AI planner returned invalid JSON ({exc.msg} at line {exc.lineno}, column {exc.colno}). "
            f"Response excerpt: {excerpt}"
        ) from exc
    if not isinstance(incoming, dict):
        raise ValueError(f"the AI planner returned {type(incoming).__name__}, but an automation plan must be a JSON object.")
    if incoming.get("error"):
        reason = str(incoming.get("error")).strip()
        raise ValueError(
            "the AI planner could not represent this request using Herald's supported automation actions. "
            f"Planner reason: {reason[:500] or 'no reason provided'}. "
            "Supported actions: assign a role, send a channel message, send a direct message, or delete messages from a selected member."
        )
    wants_existing_members = re.search(
        r"\b(existing members?|anyone who (?:doesn't|does not|don't|do not) have (?:it|that role)|"
        r"members? who (?:don't|do not|doesn't|does not) have (?:it|that role))\b",
        request_text,
        re.IGNORECASE,
    )
    if wants_existing_members and isinstance(incoming.get("actions"), list):
        for action in incoming["actions"]:
            if isinstance(action, dict) and str(action.get("type", "")).casefold() == "add_role":
                action["apply_to_existing"] = True
    return validate_plan(guild, incoming)


def save_automation(guild_id, plan, creator_id):
    item = {
        "id": uuid.uuid4().hex[:8],
        "name": plan["name"],
        "trigger": plan["trigger"],
        "condition": plan.get("condition", ""),
        "actions": plan["actions"],
        "enabled": True,
        "expires_at": int(time.time()) + int(plan["duration_seconds"]) if plan.get("trigger") == "message_sent" else None,
        "target_user_id": plan.get("target_user_id"),
        "created_by": int(creator_id),
        "created_at": int(time.time()),
    }
    guild_config(guild_id)["automations"].append(item)
    audit_event(guild_id, creator_id, "automation_created", f"created {item['name']} ({item['id']})")
    return item


def update_automation(guild, automation_id, plan, actor_id):
    item = get_automation(guild, automation_id)
    if item is None:
        raise ValueError("that automation no longer exists")
    item["name"] = plan["name"]
    item["trigger"] = plan["trigger"]
    item["condition"] = plan.get("condition", "")
    item["actions"] = plan["actions"]
    item["expires_at"] = int(time.time()) + int(plan["duration_seconds"]) if plan.get("trigger") == "message_sent" else None
    item["target_user_id"] = plan.get("target_user_id")
    audit_event(guild.id, actor_id, "automation_edited", f"updated {item['name']} ({item['id']})")
    return item


def plan_embed(plan):
    labels = {
        "member_join": "when a member joins",
        "member_leave": "when a member leaves",
        "message_contains": f"when a message contains “{plan.get('condition', '')}”",
        "message_repeat": f"when a member repeats the same message {plan.get('repeat_count', 5)} times within {plan.get('window_seconds', 10)} seconds",
        "message_sent": f"when <@{plan.get('target_user_id')}> sends a message, for {max(1, int(plan.get('duration_seconds', 600)) // 60)} minute(s)",
    }
    embed = discord.Embed(
        title="automation preview",
        description=f"**{plan['name']}**\nTrigger: {labels[plan['trigger']]}",
        color=discord.Color.blurple(),
    )
    for index, action in enumerate(plan["actions"], start=1):
        if action["type"] == "add_role":
            description = f"Assign <@&{action['role_id']}> to new members"
            if action.get("apply_to_existing"):
                description += " and existing members who don't have it yet"
        elif action["type"] == "send_message":
            description = f"Send in <#{action['channel_id']}>:\n{action['message'][:700]}"
        elif action["type"] == "delete_message":
            description = "Delete each message sent by the selected member during the active period."
        else:
            recipient = "server owner" if action["recipient"] == "server_owner" else "triggering member" if action["recipient"] == "member" else f"user {action['recipient']}"
            description = f"DM {recipient}:\n{action['message'][:700]}"
        embed.add_field(name=f"Action {index}", value=description, inline=False)
    embed.set_footer(text="Nothing is saved until an authorized person confirms.")
    return embed


class AutomationConfirmationView(discord.ui.View):
    def __init__(self, guild_id, creator_id, plan, replace_id=None):
        super().__init__(timeout=150)
        self.guild_id = int(guild_id)
        self.creator_id = int(creator_id)
        self.plan = plan
        self.replace_id = replace_id

    async def interaction_check(self, interaction):
        guild = interaction.guild
        if guild is None or not (can_manage(guild, interaction.user) or interaction.user.id == self.creator_id):
            await interaction.response.send_message("only the server owner or the person who requested this can confirm it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm and enable", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        guild = interaction.guild
        if guild is None or guild.id != self.guild_id or not has_automation_access(guild, interaction.user):
            await interaction.response.send_message("you no longer have permission to enable this automation.", ephemeral=True)
            return
        try:
            plan = validate_plan(guild, self.plan)
            item = update_automation(guild, self.replace_id, plan, interaction.user.id) if self.replace_id else save_automation(guild.id, plan, interaction.user.id)
        except Exception as exc:
            await interaction.response.send_message(f"couldn't save this automation: {str(exc)[:700]}", ephemeral=True)
            return
        result = "updated" if self.replace_id else "enabled"
        backfill_roles = [action["role_id"] for action in plan["actions"] if action["type"] == "add_role" and action.get("apply_to_existing")]
        if backfill_roles:
            for role_id in backfill_roles:
                asyncio.create_task(backfill_existing_members(guild, role_id, item["id"]))
            detail = " i'm now assigning it to existing members who don't have it yet."
        else:
            detail = ""
        await interaction.response.edit_message(content=f"{result} {item['name']} ({item['id']}).{detail}", embed=None, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="automation cancelled; nothing was saved.", embed=None, view=None)


class SetupWizardView(discord.ui.View):
    def __init__(self, guild):
        super().__init__(timeout=180)
        self.guild_id = guild.id
        self.role_id = None
        self.channel_id = None
        self.verify_channel_id = None
        self.trusted_user_ids = set()

    async def interaction_check(self, interaction):
        if interaction.guild is None or interaction.guild.id != self.guild_id or not can_manage(interaction.guild, interaction.user):
            await interaction.response.send_message("only the server owner or an authorized server manager can use this setup.", ephemeral=True)
            return False
        return True

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Choose members trusted to manage automations", min_values=1, max_values=10)
    async def choose_trusted_members(self, interaction, select):
        if not (is_owner(interaction.guild, interaction.user) or is_superuser(interaction.user)):
            await interaction.response.send_message("only the server owner or a Herald superuser can change trusted automation members.", ephemeral=True)
            return
        self.trusted_user_ids = {member.id for member in select.values if not member.bot and member.id != interaction.guild.owner_id}
        await interaction.response.send_message(f"selected {len(self.trusted_user_ids)} member(s). use the trust or untrust button to apply the change.", ephemeral=True)

    @discord.ui.button(label="Trust selected members", style=discord.ButtonStyle.primary)
    async def trust_members(self, interaction, button):
        if not (is_owner(interaction.guild, interaction.user) or is_superuser(interaction.user)):
            await interaction.response.send_message("only the server owner or a Herald superuser can grant trusted automation access.", ephemeral=True)
            return
        if not self.trusted_user_ids:
            await interaction.response.send_message("select at least one member first.", ephemeral=True)
            return
        for user_id in self.trusted_user_ids:
            grant_permission(interaction.guild.id, user_id, "automation", interaction.user.id)
        await interaction.response.send_message(f"granted automation access to {len(self.trusted_user_ids)} selected member(s).", ephemeral=True)

    @discord.ui.button(label="Untrust selected members", style=discord.ButtonStyle.danger)
    async def untrust_members(self, interaction, button):
        if not (is_owner(interaction.guild, interaction.user) or is_superuser(interaction.user)):
            await interaction.response.send_message("only the server owner or a Herald superuser can revoke trusted automation access.", ephemeral=True)
            return
        if not self.trusted_user_ids:
            await interaction.response.send_message("select at least one member first.", ephemeral=True)
            return
        for user_id in self.trusted_user_ids:
            revoke_permission(interaction.guild.id, user_id, "automation", interaction.user.id)
        await interaction.response.send_message(f"revoked automation access from {len(self.trusted_user_ids)} selected member(s).", ephemeral=True)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Choose the role new members should receive", min_values=1, max_values=1)
    async def choose_role(self, interaction, select):
        self.role_id = select.values[0].id
        await interaction.response.send_message(f"role selected: {select.values[0].mention}", ephemeral=True)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text, discord.ChannelType.news], placeholder="Choose the welcome / verification channel", min_values=1, max_values=1)
    async def choose_channel(self, interaction, select):
        self.channel_id = select.values[0].id
        await interaction.response.send_message(f"welcome channel selected: {select.values[0].mention}", ephemeral=True)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text, discord.ChannelType.news], placeholder="Choose the verification channel", min_values=1, max_values=1)
    async def choose_verify_channel(self, interaction, select):
        self.verify_channel_id = select.values[0].id
        await interaction.response.send_message(f"verification channel selected: {select.values[0].mention}", ephemeral=True)

    @discord.ui.button(label="Enable welcome setup", style=discord.ButtonStyle.success)
    async def enable(self, interaction, button):
        if not has_automation_access(interaction.guild, interaction.user):
            await interaction.response.send_message("only the server owner, a Herald superuser, or a member trusted for automations can create this automation.", ephemeral=True)
            return
        if self.role_id is None or self.channel_id is None or self.verify_channel_id is None:
            await interaction.response.send_message("choose a role, welcome channel, and verification channel first.", ephemeral=True)
            return
        try:
            role = find_role(interaction.guild, str(self.role_id))
            channel = find_text_channel(interaction.guild, str(self.channel_id))
            verify_channel = find_text_channel(interaction.guild, str(self.verify_channel_id))
            plan = validate_plan(interaction.guild, {
                "name": "welcome and verification",
                "trigger": "member_join",
                "actions": [
                    {"type": "add_role", "role": str(role.id)},
                    {
                        "type": "send_message",
                        "channel": str(channel.id),
                        "message": f"welcome {{member}}! please verify yourself in {verify_channel.mention} to unlock the server.",
                        "mention_member": True,
                    },
                ],
            })
            item = save_automation(interaction.guild.id, plan, interaction.user.id)
        except Exception as exc:
            await interaction.response.send_message(f"couldn't enable the welcome setup: {str(exc)[:700]}", ephemeral=True)
            return
        await interaction.response.edit_message(content=f"welcome automation enabled ({item['id']}). New members will receive {role.mention}, a welcome in {channel.mention}, and a verification link to {verify_channel.mention}.", view=None)


def find_automation_from_request(guild, request_text):
    items = [item for item in guild_config(guild.id)["automations"] if item.get("enabled")]
    lowered = request_text.casefold()
    id_matches = re.findall(r"\b[a-f0-9]{8}\b", lowered)
    for automation_id in id_matches:
        item = get_automation(guild, automation_id)
        if item and item.get("enabled"):
            return item
    named = [
        item for item in items
        if item.get("name", "").casefold() in lowered
        or any(word in lowered for word in item.get("name", "").casefold().split() if len(word) > 3)
    ]
    if len(named) == 1:
        return named[0]
    if len(items) == 1:
        return items[0]
    return None


async def update_role_permission(guild, role, permission_name, enabled, reason):
    updated = role.permissions
    setattr(updated, permission_name, enabled)
    await role.edit(permissions=updated, reason=reason)
    failed_channels = []
    changed_channels = 0
    if permission_name == "manage_messages":
        opposite = not enabled
        for channel in guild.channels:
            try:
                overwrite = channel.overwrites_for(role)
                if overwrite.manage_messages is opposite:
                    overwrite.manage_messages = None
                    await channel.set_permissions(role, overwrite=overwrite, reason=reason)
                    changed_channels += 1
            except (discord.Forbidden, discord.HTTPException):
                failed_channels.append(channel.name)
    return changed_channels, failed_channels


async def handle_superuser_direct_message(message, bot):
    guild = message.guild
    actor = message.author
    if guild is None or actor.bot or not (is_superuser(actor) or is_owner(guild, actor)):
        return False

    content = re.sub(r"[\x60*_~]", "", message.content or "").strip()
    lowered = content.casefold()
    if re.match(r"^!delete(?:\s|$)", content, re.IGNORECASE):
        if not is_superuser(actor):
            await message.reply("only a Herald superuser can use !delete.")
            return True
        delete_command = re.fullmatch(r"!delete\s+(\d{15,22})", content, re.IGNORECASE)
        if not delete_command:
            await message.reply("use !delete followed by the message ID.")
            return True
        target_message_id = int(delete_command.group(1))
        me = guild.me
        if me is None or not me.guild_permissions.manage_messages:
            await message.reply("i need the **Manage Messages** permission to delete messages.")
            return True
        channels = list(guild.text_channels)
        channels.extend(thread for thread in guild.threads if thread not in channels)
        found_message = None
        inaccessible = 0
        for channel in channels:
            try:
                found_message = await channel.fetch_message(target_message_id)
                break
            except discord.NotFound:
                continue
            except discord.Forbidden:
                inaccessible += 1
            except discord.HTTPException:
                continue
        if found_message is None:
            detail = " Some channels were inaccessible, so I couldn't check every location." if inaccessible else ""
            await message.reply(f"i couldn't find message {target_message_id} in this server.{detail}")
            return True
        if found_message.guild is None or found_message.guild.id != guild.id:
            await message.reply("that message isn't in this server.")
            return True
        try:
            await found_message.delete(reason=f"Message deletion requested by Herald superuser {actor.id}")
            audit_event(guild.id, actor.id, "superuser_message_deleted", f"deleted message {target_message_id} in channel {found_message.channel.id}")
            await message.reply(f"deleted message {target_message_id} from <#{found_message.channel.id}>.")
        except discord.Forbidden:
            await message.reply("discord denied the deletion. Herald needs **Manage Messages** in that channel.")
        except discord.NotFound:
            await message.reply("that message was already deleted.")
        except discord.HTTPException as exc:
            await message.reply(f"discord couldn't delete that message: {str(exc)[:350]}")
        return True
    role_permission_intent = bool(
        re.search(r"\b(role|roles)\b|<@&\d+>", content, re.IGNORECASE)
        and re.search(r"\b(permission|permissions|able to|allow|deny|manage|delete|moderate)\b", content, re.IGNORECASE)
    )
    if role_permission_intent:
        role_match = re.search(r"<@&(\d+)>", content) or re.search(
            r"\brole(?:\s+(?:with\s+)?id)?\s*[:#]?\s*(\d{15,22})", content, re.IGNORECASE
        )
        role_id = role_match.group(1) if role_match else None
        if role_id is None:
            ids = re.findall(r"(?<!\d)(\d{15,22})(?!\d)", content)
            role_id = ids[0] if len(ids) == 1 else None
        if role_id is None:
            await message.reply("which role should i update? mention it or include its role ID.")
            return True

        permission_patterns = [
            ("manage_messages", r"\b(manage|delete|remove|moderate)\b.{0,45}\b(messages?|chat)\b|\b(messages?|chat)\b.{0,45}\b(manage|delete|remove|moderate)\b"),
            ("manage_channels", r"\b(manage|edit|create|delete)\b.{0,35}\bchannels?\b"),
            ("manage_roles", r"\b(manage|edit|create|delete)\b.{0,35}\broles?\b"),
            ("manage_webhooks", r"\bmanage\b.{0,25}\bwebhooks?\b"),
            ("manage_threads", r"\bmanage\b.{0,25}\bthreads?\b"),
            ("manage_nicknames", r"\bmanage\b.{0,25}\bnicknames?\b"),
            ("view_audit_log", r"\b(view|see|access)\b.{0,25}\baudit\s*logs?\b"),
            ("moderate_members", r"\b(timeout|moderate)\b.{0,25}\bmembers?\b"),
            ("kick_members", r"\bkick\b.{0,25}\bmembers?\b"),
            ("ban_members", r"\bban\b.{0,25}\bmembers?\b"),
            ("manage_events", r"\bmanage\b.{0,25}\bevents?\b"),
            ("manage_guild", r"\bmanage\b.{0,25}\b(server|guild)\b"),
            ("administrator", r"\badministrator\b|\badmin permissions?\b"),
        ]
        permission_name = next((name for name, pattern in permission_patterns if re.search(pattern, content, re.IGNORECASE)), None)
        if permission_name is None and re.search(r"\bmessages?\b", content, re.IGNORECASE):
            permission_name = "manage_messages"
        if permission_name is None:
            await message.reply("which permission should i change? for example: manage messages, manage channels, or manage roles.")
            return True

        role = guild.get_role(int(role_id))
        if role is None or role.is_default() or role.managed:
            await message.reply("i couldn't find a normal, editable role with that ID.")
            return True
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles:
            await message.reply("i need the **Manage Roles** permission to edit role permissions.")
            return True
        if role >= me.top_role:
            await message.reply(f"my highest role needs to be above **{role.name}** before i can edit it.")
            return True
        revoke = bool(
            re.search(r"\b(remove|revoke|disable|deny|disallow)\b", content, re.IGNORECASE)
            or re.search(r"\bnot\s+(?:be\s+)?able\s+to\b", content, re.IGNORECASE)
        )
        try:
            changed_channels, failed_channels = await update_role_permission(
                guild,
                role,
                permission_name,
                not revoke,
                f"Herald role permission change requested by owner/superuser {actor.id}",
            )
            audit_event(guild.id, actor.id, "role_permission_changed", f"{role.name} ({role.id}): {permission_name}={'off' if revoke else 'on'}")
            state = "removed" if revoke else "enabled"
            extra = ""
            if permission_name == "manage_messages":
                extra = f" cleared {changed_channels} channel override(s) so the role setting applies consistently."
                if failed_channels:
                    extra += " i couldn't update overrides in: " + ", ".join(failed_channels[:8]) + "."
            await message.reply(f"done. **{permission_name.replace('_', ' ')}** is now {state} for **{role.name}**.{extra}")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await message.reply(f"discord wouldn't let me edit that role: {str(exc)[:450]}")
        return True

    self_remove_intent = bool(
        re.search(r"\b(?:remove|take\s+off|take\s+away|strip|drop|revoke)\b", content, re.IGNORECASE)
        and (
            re.search(r"\b(?:your(?:\s+own)?\s+roles?|ur(?:\s+own)?\s+roles?|yourself|urself|myself|self)\b", content, re.IGNORECASE)
            or re.search(r"\bfrom\s+(?:yourself|urself|you|ur)\b", content, re.IGNORECASE)
            or re.search(r"\bremove\s+yourself\s+from\b", content, re.IGNORECASE)
        )
        and (re.search(r"\brole\b|<@&\d+>", content, re.IGNORECASE) or len(re.findall(r"(?<!\d)\d{15,22}(?!\d)", content)) == 1)
    )
    if self_remove_intent:
        me = guild.me
        role_match = re.search(r"<@&(\d+)>", content) or re.search(
            r"\brole(?:\s+(?:with\s+)?id)?\s*[:#]?\s*(\d{15,22})\b", content, re.IGNORECASE
        )
        if role_match is None:
            numeric_ids = re.findall(r"(?<!\d)(\d{15,22})(?!\d)", content)
            role_id = numeric_ids[0] if len(numeric_ids) == 1 else None
        else:
            role_id = role_match.group(1)
        role = guild.get_role(int(role_id)) if role_id else next(
            (
                candidate for candidate in sorted(guild.roles, key=lambda item: len(item.name), reverse=True)
                if not candidate.is_default()
                and not candidate.managed
                and re.search(rf"(?<![\w]){re.escape(candidate.name.casefold())}(?![\w])", lowered)
            ),
            None,
        )
        if me is None or not me.guild_permissions.manage_roles:
            await message.reply("i need **Manage Roles** to remove one of my roles.")
            return True
        if role is None or role.is_default() or role.managed:
            await message.reply("which editable role should i remove from myself? mention it or use its name/ID.")
            return True
        if role not in me.roles:
            await message.reply(f"i don't have **{role.name}**.")
            return True
        if role >= me.top_role:
            await message.reply(f"**{role.name}** is at or above my highest role, so discord won't let me remove it.")
            return True
        try:
            await me.remove_roles(role, reason=f"Self-role removal explicitly instructed by superuser {actor.id}")
            audit_event(guild.id, actor.id, "superuser_bot_role_removed", f"Herald removed own role {role.name} ({role.id})")
            await message.reply(f"done, removed **{role.name}** from myself.")
        except (discord.Forbidden, discord.HTTPException) as exc:
            await message.reply(f"discord wouldn't let me remove that role: {str(exc)[:450]}")
        return True

    add_request = bool(re.search(r"\b(?:give|add|assign|grant|let|allow|enable)\b", content, re.IGNORECASE))
    remove_request = bool(re.search(r"\b(?:remove|take\s+away|strip|revoke)\b", content, re.IGNORECASE))
    if not (add_request or remove_request):
        return False
    is_permission_request = bool(
        re.search(r"\b(?:permission|permissions|access)\b", content, re.IGNORECASE)
        and re.search(r"\b(?:commands?|automation|automations|admin|management|manage)\b", content, re.IGNORECASE)
    )
    is_role_request = bool(re.search(r"\brole\b|<@&\d+>", content, re.IGNORECASE))
    user_mention = re.search(r"<@!?(\d+)>", content)
    target_id = int(user_mention.group(1)) if user_mention else None
    if target_id == getattr(bot.user, "id", None):
        target_id = None
    if target_id is None and re.search(r"\b(?:me|myself|my account)\b", content, re.IGNORECASE):
        target_id = actor.id
    if target_id is None:
        numeric_ids = re.findall(r"(?<!\d)(\d{15,22})(?!\d)", content)
        role_mention = re.search(r"<@&(\d+)>", content)
        if role_mention:
            numeric_ids = [item for item in numeric_ids if item != role_mention.group(1)]
        if is_permission_request and len(numeric_ids) == 1:
            target_id = int(numeric_ids[0])
    if is_permission_request and target_id is not None:
        scope = "admin" if re.search(r"\b(?:full management|admin|administrator)\b", content, re.IGNORECASE) else ("automation" if re.search(r"\bautomations?\b", content, re.IGNORECASE) else "commands")
        try:
            target = guild.get_member(target_id) or await guild.fetch_member(target_id)
            if target.id == guild.owner_id:
                await message.reply("the server owner already has full access.")
                return True
            if add_request:
                grant_permission(guild.id, target.id, scope, actor.id)
                await message.reply(f"done, <@{target.id}> now has Herald {scope} access.")
            else:
                revoke_permission(guild.id, target.id, scope, actor.id)
                await message.reply(f"done, removed Herald {scope} access from <@{target.id}>.")
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            await message.reply(f"i couldn't update that access: {str(exc)[:400]}")
        return True
    if not is_role_request:
        return False
    if target_id is None:
        await message.reply("who should receive the role? mention them, use their user ID, or say 'me'.")
        return True
    role_mention = re.search(r"<@&(\d+)>", content)
    role_id = role_mention.group(1) if role_mention else None
    if role_id is None:
        role_position = re.search(r"\brole\b", content, re.IGNORECASE)
        trailing_ids = re.findall(r"(?<!\d)(\d{15,22})(?!\d)", content[role_position.end():]) if role_position else []
        all_ids = [item for item in re.findall(r"(?<!\d)(\d{15,22})(?!\d)", content) if item != str(target_id)]
        role_id = trailing_ids[0] if len(trailing_ids) == 1 else (all_ids[0] if len(all_ids) == 1 else None)
    try:
        role = find_role(guild, role_id) if role_id else next(
            (candidate for candidate in sorted(guild.roles, key=lambda item: len(item.name), reverse=True)
             if not candidate.is_default() and not candidate.managed and candidate.name.casefold() in lowered),
            None,
        )
        if role is None:
            await message.reply("which role should i use? mention the role, include its name, or send its role ID.")
            return True
        member = guild.get_member(target_id) or await guild.fetch_member(target_id)
        if add_request:
            if role in member.roles:
                await message.reply(f"<@{member.id}> already has **{role.name}**.")
                return True
            await member.add_roles(role, reason=f"Herald direct instruction from owner/superuser {actor.id}")
            audit_event(guild.id, actor.id, "superuser_role_added", f"assigned {role.name} ({role.id}) to {member.id}")
            await message.reply(f"done, gave **{role.name}** to <@{member.id}>.")
        else:
            if role not in member.roles:
                await message.reply(f"<@{member.id}> doesn't have **{role.name}**.")
                return True
            await member.remove_roles(role, reason=f"Herald direct instruction from owner/superuser {actor.id}")
            audit_event(guild.id, actor.id, "superuser_role_removed", f"removed {role.name} ({role.id}) from {member.id}")
            await message.reply(f"done, removed **{role.name}** from <@{member.id}>.")
    except (ValueError, discord.Forbidden, discord.HTTPException) as exc:
        action = "assign" if add_request else "remove"
        await message.reply(f"i couldn't {action} that role: {str(exc)[:500]}")
    except Exception as exc:
        action = "assign" if add_request else "remove"
        await message.reply(f"i couldn't {action} that role: {type(exc).__name__}: {str(exc)[:400]}")
    return True

async def handle_owner_automation_message(message, bot, generate_ai_response):
    guild = message.guild
    if guild is None or message.author.bot:
        return False
    content = message.content or ""
    if not is_superuser(message.author) and not (bot.user and (bot.user.mentioned_in(message) or "herald" in content.casefold())):
        return False
    target_matches = re.findall(r"<@!?(\d+)>", content)
    target_id_text = next((item for item in target_matches if not bot.user or int(item) != bot.user.id), None)
    permission_request = (
        re.search(r"\b(allow|grant|enable|let|authorize|revoke|remove|make)\b", content, re.IGNORECASE)
        and re.search(r"\b(commands?|access)\b", content, re.IGNORECASE)
        and re.search(r"\b(able|use|access|permission|commands?)\b", content, re.IGNORECASE)
    )
    if target_id_text and permission_request:
        if not (is_owner(guild, message.author) or is_superuser(message.author)):
            await message.reply("only the server owner or a Herald superuser can change who has access to my commands.")
            return True
        target_id = int(target_id_text)
        if target_id == guild.owner_id or target_id == message.author.id:
            await message.reply("the server owner already has full access.")
            return True
        if re.search(r"\b(revoke|remove)\b", content, re.IGNORECASE):
            revoke_permission(guild.id, target_id, "commands", message.author.id)
            await message.reply(f"removed command access from <@{target_id}>.")
        else:
            grant_permission(guild.id, target_id, "commands", message.author.id)
            await message.reply(f"<@{target_id}> can now use Herald's delegated server commands.")
        return True
    if not has_automation_access(guild, message.author):
        return False
    cancel_request = bool(re.search(
        r"\b(stop|cancel|undo|disable|pause|don't|dont|do not|no longer|never)\b",
        content,
        re.IGNORECASE,
    ) and re.search(r"\b(automation|automations|it|that|this|doing|do that|anymore)\b", content, re.IGNORECASE))
    if cancel_request:
        item = find_automation_from_request(guild, content)
        if item is None:
            active = [entry for entry in guild_config(guild.id)["automations"] if entry.get("enabled")]
            if active:
                await message.reply("i found multiple active automations. tell me the automation name or ID so i pause the right one.")
            else:
                await message.reply("there aren't any active automations to pause.")
            return True
        item["enabled"] = False
        audit_event(guild.id, message.author.id, "automation_paused", f"{item['name']} ({item['id']})")
        await message.reply(f"got it. i've paused **{item['name']}**. it won't run again unless someone resumes it.")
        return True
    looks_like_automation = bool(re.search(
        r"\b(automate|automation|make it so|set it up|when .*joins|if .*joins|new member|welcome message|"
        r"when .*leaves|goodbye message|cooldown|timeout|mute|delete|remove|restrict|block|lock|unlock|"
        r"assign|give .*role|send .*message|if .*message|when .*message)\b",
        content,
        re.IGNORECASE,
    ))
    if not looks_like_automation:
        return False
    try:
        plan = await plan_from_request(guild, content, generate_ai_response)
    except Exception as exc:
        error_type = type(exc).__name__
        error_detail = str(exc).strip() or "no additional details were provided"
        print(
            f"[Herald automation] Request planning failed in guild {guild.id} "
            f"for user {message.author.id}: {error_type}: {error_detail}"
        )
        await message.reply(
            f"i couldn't turn that into an automation.\n"
            f"**Error:** {error_type}\n"
            f"**Details:** {error_detail[:1100]}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True
    await message.reply(embed=plan_embed(plan), view=AutomationConfirmationView(guild.id, message.author.id, plan), allowed_mentions=discord.AllowedMentions.none())
    return True


async def backfill_existing_members(guild, role_id, automation_id):
    role = guild.get_role(int(role_id))
    if role is None:
        print(f"[Herald automation] Backfill skipped in guild {guild.id}: role {role_id} no longer exists.")
        return
    me = guild.me
    if me is None or not me.guild_permissions.manage_roles or role >= me.top_role:
        print(f"[Herald automation] Backfill skipped in guild {guild.id}: Herald cannot manage role {role_id}.")
        return
    assigned = 0
    skipped = 0
    failed = 0
    try:
        async for member in guild.fetch_members(limit=None):
            if member.bot or role in member.roles:
                skipped += 1
                continue
            try:
                await member.add_roles(role, reason=f"Herald automation {automation_id} existing-member backfill")
                assigned += 1
            except (discord.Forbidden, discord.HTTPException) as exc:
                failed += 1
                print(f"[Herald automation] Backfill failed for member {member.id} in guild {guild.id}: {type(exc).__name__}: {exc}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"[Herald automation] Could not fetch members for backfill in guild {guild.id}: {type(exc).__name__}: {exc}")
        return
    print(f"[Herald automation] Backfill finished for guild {guild.id}, automation {automation_id}: {assigned} assigned, {skipped} already had role or were bots, {failed} failed.")


async def execute_actions(guild, member, automation, test=False, message=None):
    for action in automation.get("actions", []):
        if action["type"] == "add_role":
            if test or member is None:
                continue
            role = guild.get_role(int(action["role_id"]))
            if role is None:
                continue
            try:
                await member.add_roles(role, reason=f"Herald automation {automation.get('id')}")
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"[Herald automation] Role assignment failed in guild {guild.id}: {type(exc).__name__}: {exc}")
        elif action["type"] == "delete_message":
            if test or message is None:
                continue
            try:
                await message.delete(reason=f"Herald automation {automation.get('id')}")
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"[Herald automation] Message deletion failed in guild {guild.id}: {type(exc).__name__}: {exc}")
        elif action["type"] == "send_message":
            channel = guild.get_channel(int(action["channel_id"]))
            if not isinstance(channel, (discord.TextChannel, discord.Thread)):
                continue
            content = str(action.get("message", ""))[:1800]
            content = content.replace("{member}", member.mention if member is not None else "a member")
            content = content.replace("{message}", str(getattr(message, "content", ""))[:700] if message is not None else "")
            content = content.replace("{channel}", f"#{getattr(getattr(message, 'channel', None), 'name', 'unknown')}" if message is not None else "unknown")
            content = content.replace("{guild}", guild.name)
            if test:
                content = f"[automation test] {content}"
            allowed = discord.AllowedMentions(users=[member] if action.get("mention_member") and member is not None and not test else [], roles=False, everyone=False)
            try:
                await channel.send(content, allowed_mentions=allowed)
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"[Herald automation] Message action failed in guild {guild.id}: {type(exc).__name__}: {exc}")
        elif action["type"] == "send_dm":
            recipient = action.get("recipient", "server_owner")
            target = guild.get_member(guild.owner_id) if recipient == "server_owner" else member if recipient == "member" else guild.get_member(int(recipient))
            if target is None and recipient == "server_owner":
                try:
                    target = await guild.fetch_member(guild.owner_id)
                except (discord.Forbidden, discord.HTTPException):
                    target = None
            if target is None and recipient not in ("server_owner", "member"):
                try:
                    target = await guild.fetch_member(int(recipient))
                except (discord.Forbidden, discord.HTTPException):
                    target = None
            if target is None:
                print(f"[Herald automation] Could not resolve DM recipient {recipient} in guild {guild.id}.")
                continue
            content = str(action.get("message", ""))[:1800]
            content = content.replace("{member}", member.mention if member is not None else "a member")
            content = content.replace("{message}", str(getattr(message, "content", ""))[:700] if message is not None else "")
            content = content.replace("{channel}", f"#{getattr(getattr(message, 'channel', None), 'name', 'unknown')}" if message is not None else "unknown")
            content = content.replace("{guild}", guild.name)
            if test:
                content = f"[automation test] {content}"
            try:
                await target.send(content, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"[Herald automation] DM action failed in guild {guild.id}: {type(exc).__name__}: {exc}")


async def member_join_event(bot, member):
    if member.bot:
        return
    config = guild_config(member.guild.id)
    config["last_activity"].setdefault(str(member.id), int(time.time()))
    save_data()
    for automation in list(config["automations"]):
        if automation.get("enabled") and automation.get("trigger") == "member_join":
            await execute_actions(member.guild, member, automation)


async def member_leave_event(bot, member):
    if member.bot:
        return
    config = guild_config(member.guild.id)
    for automation in list(config["automations"]):
        if automation.get("enabled") and automation.get("trigger") == "member_leave":
            await execute_actions(member.guild, member, automation)


async def message_tracking(message):
    if message.guild is None or message.author.bot:
        return False
    config = guild_config(message.guild.id)
    config["last_activity"][str(message.author.id)] = int(time.time())
    inactivity = config["inactivity"]
    if str(message.author.id) in inactivity.get("notified", []):
        inactivity["notified"].remove(str(message.author.id))
    save_data()
    for automation in list(config["automations"]):
        if not automation.get("enabled"):
            continue
        trigger = automation.get("trigger")
        if trigger == "message_sent":
            expires_at = automation.get("expires_at")
            if expires_at and int(time.time()) >= int(expires_at):
                automation["enabled"] = False
                audit_event(message.guild.id, automation.get("created_by"), "automation_expired", f"{automation.get('name', 'automation')} ({automation.get('id')})")
                continue
            if int(automation.get("target_user_id", 0)) == message.author.id:
                await execute_actions(message.guild, message.author, automation, message=message)
                if any(action.get("type") == "delete_message" for action in automation.get("actions", [])):
                    return True
            continue
        matched = False
        if trigger == "message_contains":
            matched = bool(automation.get("condition")) and automation["condition"].casefold() in (message.content or "").casefold()
        elif trigger == "message_repeat":
            content = re.sub(r"\s+", " ", (message.content or "").strip()).casefold()
            if content:
                key = (message.guild.id, message.author.id, automation.get("id"), content)
                now = time.monotonic()
                bucket = MESSAGE_REPEAT_WINDOWS[key]
                bucket.append(now)
                window = int(automation.get("window_seconds", 10))
                while bucket and now - bucket[0] > window:
                    bucket.popleft()
                threshold = int(automation.get("repeat_count", 5))
                if len(bucket) >= threshold and now - MESSAGE_REPEAT_COOLDOWNS.get(key, 0) >= 60:
                    MESSAGE_REPEAT_COOLDOWNS[key] = now
                    matched = True
        if matched:
            await execute_actions(message.guild, message.author, automation, message=message)
    return False

async def maintenance_loop(bot):
    last_inactivity_check = 0
    while not bot.is_closed():
        now = int(time.time())
        changed = False
        for guild_id, config in DATA.get("guilds", {}).items():
            for automation in config.get("automations", []):
                expires_at = automation.get("expires_at")
                if automation.get("enabled") and automation.get("trigger") == "message_sent" and expires_at and now >= int(expires_at):
                    automation["enabled"] = False
                    audit_event(int(guild_id), automation.get("created_by"), "automation_expired", f"{automation.get('name', 'automation')} ({automation.get('id')})")
                    changed = True
        pending = []
        for item in DATA.get("scheduled", []):
            if int(item.get("run_at", 0)) > now:
                pending.append(item)
                continue
            guild = bot.get_guild(int(item.get("guild_id", 0)))
            channel = guild.get_channel(int(item.get("channel_id", 0))) if guild else None
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                try:
                    await channel.send(str(item.get("message", ""))[:1900], allowed_mentions=discord.AllowedMentions.none())
                    changed = True
                except (discord.Forbidden, discord.HTTPException):
                    item["attempts"] = int(item.get("attempts", 0)) + 1
                    if item["attempts"] < 3:
                        pending.append(item)
                    changed = True
            else:
                item["attempts"] = int(item.get("attempts", 0)) + 1
                if item["attempts"] < 3:
                    pending.append(item)
                changed = True
        DATA["scheduled"] = pending
        if now - last_inactivity_check >= 3600:
            last_inactivity_check = now
            for guild_id, config in DATA.get("guilds", {}).items():
                settings = config.get("inactivity", {})
                if not settings.get("enabled") or not settings.get("channel_id"):
                    continue
                guild = bot.get_guild(int(guild_id))
                channel = guild.get_channel(int(settings["channel_id"])) if guild else None
                if not isinstance(channel, (discord.TextChannel, discord.Thread)):
                    continue
                days = max(1, min(365, int(settings.get("days", 14))))
                notified = set(settings.get("notified", []))
                for user_id, last_seen in config.get("last_activity", {}).items():
                    if user_id in notified or now - int(last_seen) < days * 86400:
                        continue
                    member = guild.get_member(int(user_id))
                    if member is None or member.bot:
                        continue
                    try:
                        await channel.send(f"{member.display_name} hasn't chatted here for {days}+ days.", allowed_mentions=discord.AllowedMentions.none())
                        notified.add(user_id)
                        changed = True
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                settings["notified"] = sorted(notified)
        if changed:
            save_data()
        await asyncio.sleep(30)


async def start_maintenance(bot):
    task = getattr(bot, "_herald_maintenance_task", None)
    if task is None or task.done():
        bot._herald_maintenance_task = asyncio.create_task(maintenance_loop(bot))


class TriviaView(discord.ui.View):
    def __init__(self, question):
        super().__init__(timeout=90)
        self.question = question
        for index, option in enumerate(question["options"]):
            button = discord.ui.Button(label=option, style=discord.ButtonStyle.secondary)
            async def choose(interaction, selected=index):
                if selected == self.question["answer"]:
                    for child in self.children:
                        child.disabled = True
                    await interaction.response.edit_message(
                        content=f"correct, {interaction.user.mention}! {self.question['explanation']}",
                        view=self,
                    )
                    self.stop()
                else:
                    await interaction.response.send_message("not quite, try another option :>", ephemeral=True)
            button.callback = choose
            self.add_item(button)


class RiddleView(discord.ui.View):
    def __init__(self, answer):
        super().__init__(timeout=120)
        self.answer = answer

    @discord.ui.button(label="reveal answer", style=discord.ButtonStyle.secondary)
    async def reveal(self, interaction, button):
        button.disabled = True
        await interaction.response.edit_message(content=f"the answer is **{self.answer}**.", view=self)


class WouldYouRatherView(discord.ui.View):
    def __init__(self, first, second):
        super().__init__(timeout=120)
        for label in (first, second):
            button = discord.ui.Button(label=label[:80], style=discord.ButtonStyle.primary)
            async def choose(interaction, selected=label):
                await interaction.response.send_message(f"{interaction.user.mention} chose **{selected}**.")
            button.callback = choose
            self.add_item(button)



CHESS_PIECES = {
    "K": "♔", "Q": "♕", "R": "♖", "B": "♗", "N": "♘", "P": "♙",
    "k": "♚", "q": "♛", "r": "♜", "b": "♝", "n": "♞", "p": "♟",
}


def chess_board_file(board, selected_from=None):
    import io
    from PIL import Image, ImageDraw, ImageFont
    tile = 112
    margin = 64
    size = tile * 8 + margin * 2
    image = Image.new("RGB", (size, size), (22, 26, 35))
    draw = ImageDraw.Draw(image)
    try:
        piece_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 76)
        label_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 23)
        title_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 27)
    except OSError:
        piece_font = ImageFont.load_default()
        label_font = ImageFont.load_default()
        title_font = ImageFont.load_default()
    legal_destinations = {move.to_square for move in board.legal_moves if selected_from is not None and move.from_square == selected_from}
    last_squares = set()
    if board.move_stack:
        last = board.peek()
        last_squares = {last.from_square, last.to_square}
    draw.rounded_rectangle((10, 10, size - 10, size - 10), radius=28, fill=(31, 37, 48), outline=(67, 78, 91), width=3)
    draw.text((margin, 20), "HERALD CHESS", font=title_font, fill=(231, 237, 241))
    turn_text = "YOUR TURN · WHITE" if board.turn == chess.WHITE else "HERALD · BLACK"
    if board.is_game_over():
        turn_text = "GAME OVER"
    draw.text((size - margin - 255, 25), turn_text, font=label_font, fill=(177, 205, 194))
    for row in range(8):
        rank = 7 - row
        for file_index in range(8):
            square = chess.square(file_index, rank)
            x0 = margin + file_index * tile
            y0 = margin + 42 + row * tile
            x1 = x0 + tile
            y1 = y0 + tile
            fill = (235, 229, 215) if (file_index + rank) % 2 == 0 else (105, 137, 126)
            if square in last_squares:
                fill = (205, 168, 77)
            if square == selected_from:
                fill = (232, 190, 75)
            draw.rectangle((x0, y0, x1, y1), fill=fill)
            piece = board.piece_at(square)
            if piece:
                glyph = CHESS_PIECES[piece.symbol()]
                center = (x0 + tile // 2, y0 + tile // 2 - 2)
                if piece.color == chess.WHITE:
                    draw.ellipse((x0 + 17, y0 + 15, x1 - 17, y1 - 15), fill=(246, 246, 239), outline=(50, 58, 68), width=4)
                    draw.text(center, glyph, font=piece_font, fill=(48, 55, 66), anchor="mm", stroke_width=1, stroke_fill=(48, 55, 66))
                else:
                    draw.ellipse((x0 + 17, y0 + 15, x1 - 17, y1 - 15), fill=(43, 49, 59), outline=(229, 232, 224), width=4)
                    draw.text(center, glyph, font=piece_font, fill=(245, 245, 235), anchor="mm", stroke_width=1, stroke_fill=(245, 245, 235))
            elif square in legal_destinations:
                cx, cy = x0 + tile // 2, y0 + tile // 2
                draw.ellipse((cx - 13, cy - 13, cx + 13, cy + 13), fill=(37, 49, 55), outline=(245, 245, 235), width=3)
    for row in range(8):
        rank = 7 - row
        y = margin + 42 + row * tile + tile // 2
        draw.text((margin - 31, y), str(rank + 1), font=label_font, fill=(206, 215, 222), anchor="mm")
        draw.text((size - margin + 31, y), str(rank + 1), font=label_font, fill=(206, 215, 222), anchor="mm")
    for file_index in range(8):
        x = margin + file_index * tile + tile // 2
        draw.text((x, size - 22), chess.FILE_NAMES[file_index], font=label_font, fill=(206, 215, 222), anchor="mm")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return discord.File(buffer, filename="chess_board.png")


def chess_embed(board, player_name, ai_note="", mode="notation", selected_from=None):
    embed = discord.Embed(title="♟ herald chess", color=discord.Color.blurple())
    if board.is_checkmate():
        result = "checkmate — " + ("Herald wins." if board.turn == chess.WHITE else f"{player_name} wins!")
    elif board.is_stalemate():
        result = "draw by stalemate."
    elif board.is_insufficient_material():
        result = "draw — insufficient material."
    elif board.can_claim_threefold_repetition() or board.can_claim_fifty_moves():
        result = "a draw can be claimed."
    elif board.is_check():
        result = "check! your king is under attack."
    else:
        result = "your move." if board.turn == chess.WHITE else "Herald is thinking..."
    embed.add_field(name="turn", value=result, inline=False)
    embed.add_field(name="how to move", value="choose a piece, then choose one of the highlighted squares" if mode == "piece" else "choose a move in chess notation (e4, Nf3, etc.)", inline=False)
    if board.move_stack:
        last = board.peek()
        embed.add_field(name="last move", value=f"{chess.square_name(last.from_square)} → {chess.square_name(last.to_square)}", inline=True)
    if ai_note:
        embed.add_field(name="Herald", value=ai_note[:250], inline=False)
    embed.set_footer(text=f"{player_name} · white  |  Herald · black")
    embed.set_image(url="attachment://chess_board.png")
    return embed


def chess_render(board, player_name, ai_note="", mode="piece", selected_from=None):
    return chess_embed(board, player_name, ai_note, mode, selected_from), chess_board_file(board, selected_from)


class ChessMoveSelect(discord.ui.Select):
    def __init__(self, game):
        self.game = game
        legal_moves = list(game.board.legal_moves)
        start = game.page * 25
        page_moves = legal_moves[start:start + 25]
        options = [
            discord.SelectOption(
                label=f"{game.board.san(move)} · {move.uci()}"[:100],
                value=move.uci(),
                description=f"move {start + index + 1} of {len(legal_moves)}",
            )
            for index, move in enumerate(page_moves)
        ]
        super().__init__(
            placeholder="choose a move (e4, Nf3, etc.)",
            min_values=1,
            max_values=1,
            options=options,
            disabled=not options,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.game.play_user_move(interaction, self.values[0])


class ChessPieceSelect(discord.ui.Select):
    def __init__(self, game):
        self.game = game
        pieces = {}
        for move in game.board.legal_moves:
            piece = game.board.piece_at(move.from_square)
            pieces[move.from_square] = piece
        options = [
            discord.SelectOption(
                label=f"{CHESS_PIECES[piece.symbol()]} {chess.square_name(square)} · {piece_name(piece)}",
                value=str(square),
                description=f"{sum(1 for move in game.board.legal_moves if move.from_square == square)} legal destination(s)",
            )
            for square, piece in sorted(pieces.items())
        ]
        super().__init__(
            placeholder="1. choose the piece you want to move",
            min_values=1,
            max_values=1,
            options=options[:25],
            disabled=not options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        self.game.selected_from = int(self.values[0])
        self.game.destination_page = 0
        await interaction.response.edit_message(
            embed=chess_render(self.game.board, self.game.player_name, self.game.ai_note, "piece", self.game.selected_from)[0],
            attachments=[chess_board_file(self.game.board, self.game.selected_from)],
            view=ChessGameView(
                self.game.board, self.game.player_id, self.game.player_name,
                self.game.generate_ai_response, mode="piece",
                selected_from=self.game.selected_from,
            ),
        )


def piece_name(piece):
    return {
        chess.PAWN: "pawn", chess.KNIGHT: "knight", chess.BISHOP: "bishop",
        chess.ROOK: "rook", chess.QUEEN: "queen", chess.KING: "king",
    }[piece.piece_type]


class ChessDestinationSelect(discord.ui.Select):
    def __init__(self, game):
        self.game = game
        moves = [
            move for move in game.board.legal_moves
            if move.from_square == game.selected_from
        ]
        start = game.destination_page * 25
        page_moves = moves[start:start + 25]
        options = [
            discord.SelectOption(
                label=f"{chess.square_name(move.to_square)}" + (f" · promote to {chess.piece_name(move.promotion)}" if move.promotion else ""),
                value=move.uci(),
                description=f"move {start + index + 1} of {len(moves)}",
            )
            for index, move in enumerate(page_moves)
        ]
        super().__init__(
            placeholder="2. choose where to move it",
            min_values=1,
            max_values=1,
            options=options,
            disabled=not options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        await self.game.play_user_move(interaction, self.values[0])


class ChessModeView(discord.ui.View):
    def __init__(self, player_id, player_name, generate_ai_response):
        super().__init__(timeout=180)
        self.player_id = player_id
        self.player_name = player_name
        self.generate_ai_response = generate_ai_response

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("this is someone else's chess game.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Select piece → select square", style=discord.ButtonStyle.success)
    async def piece_mode(self, interaction, button):
        board = chess.Board()
        view = ChessGameView(board, self.player_id, self.player_name, self.generate_ai_response, mode="piece")
        await interaction.response.edit_message(
            content="move mode: choose a piece, then choose its destination.",
            embed=chess_render(board, self.player_name, "", "piece")[0],
            attachments=[chess_board_file(board)],
            view=view,
        )

    @discord.ui.button(label="Chess notation (e4, Nf3)", style=discord.ButtonStyle.primary)
    async def notation_mode(self, interaction, button):
        board = chess.Board()
        view = ChessGameView(board, self.player_id, self.player_name, self.generate_ai_response, mode="notation")
        await interaction.response.edit_message(
            content="move mode: choose a move written in chess notation.",
            embed=chess_render(board, self.player_name, "", "notation")[0],
            attachments=[chess_board_file(board)],
            view=view,
        )


class ChessGameView(discord.ui.View):
    def __init__(self, board, player_id, player_name, generate_ai_response, page=0, ai_note="", mode="notation", selected_from=None, destination_page=0):
        super().__init__(timeout=600)
        self.board = board
        self.player_id = player_id
        self.player_name = player_name
        self.generate_ai_response = generate_ai_response
        self.page = page
        self.ai_note = ai_note
        self.mode = mode
        self.selected_from = selected_from
        self.destination_page = destination_page
        legal_count = board.legal_moves.count()
        self.page_count = max(1, (legal_count + 24) // 25)
        if mode == "piece":
            self.add_item(ChessPieceSelect(self) if selected_from is None else ChessDestinationSelect(self))
            if selected_from is not None:
                self.add_item(ChessPieceSelect(self))
        else:
            self.add_item(ChessMoveSelect(self))
        self.previous_page.disabled = page <= 0
        self.next_page.disabled = page >= self.page_count - 1
        if mode == "piece" and selected_from is not None:
            destinations = sum(1 for move in board.legal_moves if move.from_square == selected_from)
            self.destination_page_count = max(1, (destinations + 24) // 25)
            self.previous_page.disabled = self.destination_page <= 0
            self.next_page.disabled = self.destination_page >= self.destination_page_count - 1

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("this is someone else's chess game.", ephemeral=True)
            return False
        return True

    async def refresh(self, interaction):
        if self.board.is_game_over():
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(
                embed=chess_render(self.board, self.player_name, self.ai_note, self.mode)[0],
                attachments=[chess_board_file(self.board)],
                view=self,
            )
            self.stop()
            return
        new_view = ChessGameView(
            self.board, self.player_id, self.player_name, self.generate_ai_response,
            min(self.page, max(0, (self.board.legal_moves.count() - 1) // 25)),
            self.ai_note, self.mode,
        )
        await interaction.edit_original_response(
            embed=chess_render(self.board, self.player_name, self.ai_note, self.mode)[0],
            attachments=[chess_board_file(self.board)],
            view=new_view,
        )

    async def play_user_move(self, interaction, uci):
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            await interaction.response.send_message("that move isn't valid.", ephemeral=True)
            return
        if move not in self.board.legal_moves or self.board.turn != chess.WHITE:
            await interaction.response.send_message("that move isn't legal in this position.", ephemeral=True)
            return
        await interaction.response.defer()
        self.board.push(move)
        self.ai_note = ""
        if not self.board.is_game_over():
            legal_moves = list(self.board.legal_moves)
            prompt = (
                "You are playing a legal chess game as Black. Choose exactly one move from the supplied legal UCI "
                "moves. Return only the UCI move, with no explanation.\n"
                f"Current FEN: {self.board.fen()}\n"
                f"Legal moves: {', '.join(move.uci() for move in legal_moves)}"
            )
            try:
                response = await self.generate_ai_response([
                    {"role": "system", "content": "Play chess carefully. You must choose only a move from the legal move list."},
                    {"role": "user", "content": prompt},
                ])
                raw = response[0] if isinstance(response, tuple) else response
                matches = re.findall(r"(?<![a-h1-8])([a-h][1-8][a-h][1-8][qrbn]?)(?![a-h1-8])", str(raw).lower())
                ai_move = next(
                    (chess.Move.from_uci(candidate) for candidate in matches if chess.Move.from_uci(candidate) in self.board.legal_moves),
                    None,
                )
                if ai_move is None:
                    ai_move = random.choice(legal_moves)
                    self.ai_note = "couldn't parse a legal move from my model, so I picked a legal move instead."
                self.board.push(ai_move)
            except Exception:
                ai_move = random.choice(legal_moves)
                self.board.push(ai_move)
                self.ai_note = "my move generator hiccupped, so I picked a legal move instead."
        await self.refresh(interaction)

    @discord.ui.button(label="previous", style=discord.ButtonStyle.secondary, row=2)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.mode == "piece" and self.selected_from is not None:
            self.destination_page = max(0, self.destination_page - 1)
            new_view = ChessGameView(
                self.board, self.player_id, self.player_name, self.generate_ai_response,
                self.page, self.ai_note, self.mode, self.selected_from, self.destination_page,
            )
        else:
            self.page = max(0, self.page - 1)
            new_view = ChessGameView(
                self.board, self.player_id, self.player_name, self.generate_ai_response,
                self.page, self.ai_note, self.mode,
            )
        await interaction.response.edit_message(
            embed=chess_render(self.board, self.player_name, self.ai_note, self.mode)[0],
            attachments=[chess_board_file(self.board)],
            view=new_view,
        )

    @discord.ui.button(label="next", style=discord.ButtonStyle.secondary, row=2)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.mode == "piece" and self.selected_from is not None:
            self.destination_page = min(self.destination_page_count - 1, self.destination_page + 1)
            new_view = ChessGameView(
                self.board, self.player_id, self.player_name, self.generate_ai_response,
                self.page, self.ai_note, self.mode, self.selected_from, self.destination_page,
            )
        else:
            self.page = min(self.page_count - 1, self.page + 1)
            new_view = ChessGameView(
                self.board, self.player_id, self.player_name, self.generate_ai_response,
                self.page, self.ai_note, self.mode,
            )
        await interaction.response.edit_message(
            embed=chess_render(self.board, self.player_name, self.ai_note, self.mode)[0],
            attachments=[chess_board_file(self.board)],
            view=new_view,
        )

    @discord.ui.button(label="change piece", style=discord.ButtonStyle.secondary, row=3)
    async def change_piece(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.mode != "piece" or self.selected_from is None:
            await interaction.response.send_message("you're already choosing a piece.", ephemeral=True)
            return
        new_view = ChessGameView(
            self.board, self.player_id, self.player_name, self.generate_ai_response,
            mode="piece",
        )
        await interaction.response.edit_message(
            embed=chess_render(self.board, self.player_name, self.ai_note, self.mode)[0],
            attachments=[chess_board_file(self.board)],
            view=new_view,
        )

    @discord.ui.button(label="resign", style=discord.ButtonStyle.danger, row=3)
    async def resign(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=f"{self.player_name} resigned. Herald wins this one.",
            embed=chess_render(self.board, self.player_name, "game ended by resignation.", self.mode)[0],
            attachments=[chess_board_file(self.board)],
            view=self,
        )
        self.stop()


def checkers_directions(piece):
    if piece.isupper():
        return [(-1, -1), (-1, 1), (1, -1), (1, 1)]
    return [(-1, -1), (-1, 1)] if piece == "r" else [(1, -1), (1, 1)]


def checkers_captures_from(board, row, col):
    piece = board[row][col]
    paths = []

    def search(position_board, current_row, current_col, path, captured_any):
        found = False
        for dr, dc in checkers_directions(piece):
            mr, mc = current_row + dr, current_col + dc
            nr, nc = current_row + 2 * dr, current_col + 2 * dc
            if not (0 <= nr < 8 and 0 <= nc < 8 and 0 <= mr < 8 and 0 <= mc < 8):
                continue
            middle = position_board[mr][mc]
            if not middle or middle.lower() == piece.lower() or position_board[nr][nc]:
                continue
            next_board = [line[:] for line in position_board]
            next_board[current_row][current_col] = ""
            next_board[mr][mc] = ""
            promoted = piece == "r" and nr == 0 or piece == "b" and nr == 7
            next_board[nr][nc] = piece.upper() if promoted else piece
            next_path = path + [(nr, nc)]
            if promoted:
                paths.append(next_path)
                found = True
            else:
                before = len(paths)
                search(next_board, nr, nc, next_path, True)
                found = found or len(paths) > before
        if not found and captured_any:
            paths.append(path)

    search(board, row, col, [(row, col)], False)
    return paths


def checkers_legal_moves(board, side):
    captures = []
    simple = []
    for row in range(8):
        for col in range(8):
            piece = board[row][col]
            if not piece or piece.lower() != side:
                continue
            captures.extend(checkers_captures_from(board, row, col))
            for dr, dc in checkers_directions(piece):
                nr, nc = row + dr, col + dc
                if 0 <= nr < 8 and 0 <= nc < 8 and not board[nr][nc]:
                    simple.append([(row, col), (nr, nc)])
    return captures if captures else simple


def apply_checkers_move(board, path):
    row, col = path[0]
    piece = board[row][col]
    board[row][col] = ""
    previous = path[0]
    for current in path[1:]:
        if abs(current[0] - previous[0]) == 2:
            mr = (current[0] + previous[0]) // 2
            mc = (current[1] + previous[1]) // 2
            board[mr][mc] = ""
        previous = current
    if piece == "r" and path[-1][0] == 0:
        piece = "R"
    elif piece == "b" and path[-1][0] == 7:
        piece = "B"
    board[path[-1][0]][path[-1][1]] = piece


def checkers_board_text(board):
    rows = ["   A B C D E F G H"]
    for row in range(8):
        cells = []
        for col in range(8):
            piece = board[row][col]
            cells.append({"r": "🔴", "R": "🔴", "b": "⚫", "B": "⚫"}.get(piece, "▫️" if (row + col) % 2 else "⬛"))
        rows.append(f"{8-row}  " + " ".join(cells) + f"  {8-row}")
    rows.append("   A B C D E F G H")
    return "\n".join(rows)


def checkers_embed(board, player_name, note=""):
    embed = discord.Embed(title="herald · checkers", description=f"{chr(96)*3}text\n{checkers_board_text(board)}\n{chr(96)*3}", color=discord.Color.blurple())
    red_count = sum(piece.lower() == "r" for line in board for piece in line if piece)
    black_count = sum(piece.lower() == "b" for line in board for piece in line if piece)
    embed.add_field(name="pieces", value=f"{player_name}: {red_count} · Herald: {black_count}", inline=True)
    embed.add_field(name="turn", value=note or "your turn", inline=True)
    return embed


class CheckersMoveSelect(discord.ui.Select):
    def __init__(self, game):
        self.game = game
        moves = checkers_legal_moves(game.board, "r")
        options = []
        for path in moves[:25]:
            route = " → ".join(f"{chr(65+col)}{8-row}" for row, col in path)
            value = ";".join(f"{row},{col}" for row, col in path)
            options.append(discord.SelectOption(label=route[:100], value=value, description="capture" if len(path) > 2 else "move"))
        super().__init__(placeholder="choose a legal move", min_values=1, max_values=1, options=options, disabled=not options)

    async def callback(self, interaction):
        path = [tuple(map(int, pair.split(","))) for pair in self.values[0].split(";")]
        await self.game.play_move(interaction, path)


CHESS_REQUEST_PATTERN = re.compile(
    r"\b(?:play|start|begin)\s+(?:(?:a|the)\s+)?(?:game\s+of\s+)?chess\b|"
    r"\b(?:start|begin)\s+(?:a\s+)?chess\s+game\b|"
    r"\bchallenge\s+(?:me\s+)?to\s+(?:a\s+)?(?:game\s+of\s+)?chess\b|"
    r"\b(?:let'?s|lets|wanna|want\s+to|can\s+we|could\s+we)\s+play\s+(?:a\s+)?(?:game\s+of\s+)?chess\b",
    re.IGNORECASE,
)


def is_natural_chess_request(content):
    text = re.sub(r"<@!?\d+>", " ", str(content or ""))
    text = re.sub(r"\bherald\b", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return False
    if re.search(r"\b(?:don't|dont|do not|never|can't|cannot)\b.{0,25}\b(?:play|start|begin|challenge)\b", text, re.IGNORECASE):
        return False
    return bool(
        CHESS_REQUEST_PATTERN.search(text)
        or re.fullmatch(r"(?:hey\s+)?(?:please\s+)?chess[?!. ]*", text, re.IGNORECASE)
    )


def chess_game_start_payload(user, generate_ai_response):
    board = chess.Board()
    view = ChessGameView(board, user.id, user.display_name, generate_ai_response, mode="piece")
    embed, file = chess_render(board, user.display_name, mode="piece")
    return {
        "content": "your game is ready. choose a piece, then pick a highlighted destination.",
        "embed": embed,
        "view": view,
        "file": file,
    }

async def handle_natural_chess_request(message, generate_ai_response):
    if message.author.bot or not is_natural_chess_request(message.content):
        return False
    try:
        await message.reply(
            **chess_game_start_payload(message.author, generate_ai_response),
            mention_author=False,
        )
    except (discord.Forbidden, discord.HTTPException) as exc:
        print(f"[Herald games] Could not start natural-language chess for user {message.author.id}: {type(exc).__name__}: {exc}")
        try:
            await message.channel.send("i couldn't start the chess game here. check that Herald can send messages and use embeds.")
        except (discord.Forbidden, discord.HTTPException):
            pass
    return True


class CheckersGameView(discord.ui.View):
    def __init__(self, board, player_id, player_name):
        super().__init__(timeout=900)
        self.board = board
        self.player_id = player_id
        self.player_name = player_name
        if checkers_legal_moves(board, "r"):
            self.add_item(CheckersMoveSelect(self))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("this is someone else's checkers game.", ephemeral=True)
            return False
        return True

    async def play_move(self, interaction, path):
        if path not in checkers_legal_moves(self.board, "r"):
            await interaction.response.send_message("that move isn't legal in this position.", ephemeral=True)
            return
        await interaction.response.defer()
        apply_checkers_move(self.board, path)
        black_moves = checkers_legal_moves(self.board, "b")
        black_count = sum(piece.lower() == "b" for line in self.board for piece in line if piece)
        if not black_moves or black_count == 0:
            await interaction.edit_original_response(content=f"{self.player_name} wins! Herald has no legal moves left.", embed=checkers_embed(self.board, self.player_name, "you win"), view=None)
            self.stop()
            return
        longest = max((len(move) for move in black_moves), default=0)
        candidates = [move for move in black_moves if len(move) == longest] if longest > 2 else black_moves
        apply_checkers_move(self.board, random.choice(candidates))
        red_moves = checkers_legal_moves(self.board, "r")
        red_count = sum(piece.lower() == "r" for line in self.board for piece in line if piece)
        if not red_moves or red_count == 0:
            await interaction.edit_original_response(content="Herald wins this round.", embed=checkers_embed(self.board, self.player_name, "Herald wins"), view=None)
            self.stop()
            return
        await interaction.edit_original_response(embed=checkers_embed(self.board, self.player_name, "your turn"), view=CheckersGameView(self.board, self.player_id, self.player_name))

    @discord.ui.button(label="resign", style=discord.ButtonStyle.danger, row=1)
    async def resign(self, interaction, button):
        await interaction.response.edit_message(content=f"{self.player_name} resigned. Herald wins.", embed=checkers_embed(self.board, self.player_name, "resigned"), view=None)
        self.stop()





class LandingGameState:
    def __init__(self, player_id, player_name):
        self.player_id = int(player_id)
        self.player_name = str(player_name)[:80]
        self.altitude_ft = 1500.0
        self.distance_nm = 5.0
        self.speed_kts = 145.0
        self.throttle = 52
        self.pitch = 0
        self.bank = 0
        self.gear_down = False
        self.flaps = 0
        self.fpm = -650.0
        self.elapsed_seconds = 0.0
        self.finished = False
        self.touchdown_fpm = None
        self.result = None
        self.lateral_offset = 0.0
        self.message = "established on approach"
        self.message_obj = None
        self.task = None
        self.last_update = time.monotonic()

    def step(self, dt=1.0):
        if self.finished:
            return self
        dt = max(0.0, min(float(dt), 2.5))
        target_fpm = -650 + self.pitch * 175 + (self.throttle - 52) * 9
        self.fpm += (target_fpm - self.fpm) * min(1.0, dt * 0.75)
        self.fpm = max(-1800.0, min(1000.0, self.fpm))
        drag = self.flaps * 0.12 + (0.45 if self.gear_down else 0.0)
        self.speed_kts = max(65.0, min(220.0, self.speed_kts + ((self.throttle - 52) * 0.22 - drag) * dt))
        self.altitude_ft += self.fpm * dt / 60.0
        self.distance_nm -= self.speed_kts * dt / 3600.0
        self.lateral_offset += self.bank * 0.018 * dt
        self.lateral_offset = max(-1.0, min(1.0, self.lateral_offset))
        self.elapsed_seconds += dt
        if self.altitude_ft <= 0 or self.distance_nm <= 0:
            self.touchdown_fpm = round(self.fpm)
            if self.distance_nm <= 0 and self.altitude_ft > 120:
                self.result = "overshoot"
            elif self.altitude_ft <= 0 and self.distance_nm > 0.12:
                self.result = "short"
            elif abs(self.lateral_offset) > 0.72:
                self.result = "missed"
            else:
                self.result = "touchdown"
            self.finished = True
        return self


def landing_visual(state):
    from PIL import Image, ImageDraw, ImageFont
    width, height = 960, 540
    image = Image.new("RGB", (width, height), (92, 166, 213))
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    horizon = int(255 + max(-22, min(22, state.pitch * 7)))
    draw.rectangle((0, horizon, width, height), fill=(76, 112, 76))
    draw.rectangle((0, horizon - 3, width, horizon + 3), fill=(205, 222, 224))
    for x in range(45, width, 125):
        draw.ellipse((x, horizon - 48, x + 65, horizon - 26), fill=(227, 238, 241))
    center = int(width / 2 + state.lateral_offset * 245 + state.bank * 15)
    near_half = int(80 + max(0, 1.0 - state.distance_nm / 5.0) * 300)
    far_half = max(8, int(near_half * 0.045))
    top_y = max(horizon + 5, int(horizon + max(0, state.distance_nm) * 15))
    top_y = min(height - 100, top_y)
    bottom_y = height + 30
    draw.polygon([(center - far_half, top_y), (center + far_half, top_y), (center + near_half, bottom_y), (center - near_half, bottom_y)], fill=(66, 68, 73))
    draw.polygon([(center - int(far_half * .13), top_y), (center + int(far_half * .13), top_y), (center + int(near_half * .13), bottom_y), (center - int(near_half * .13), bottom_y)], fill=(235, 235, 224))
    for fraction in (0.22, 0.42, 0.64, 0.86):
        y = int(top_y + (bottom_y - top_y) * fraction)
        half = int(far_half + (near_half - far_half) * fraction)
        stripe_h = max(2, int(2 + fraction * 12))
        draw.rectangle((center - half, y, center - int(half * .72), y + stripe_h), fill=(239, 239, 229))
        draw.rectangle((center + int(half * .72), y, center + half, y + stripe_h), fill=(239, 239, 229))
    draw.rectangle((0, 0, width, 66), fill=(12, 20, 31))
    draw.text((22, 17), f"RUNWAY 09   {max(0, state.distance_nm):.2f} NM", font=font, fill=(255, 255, 255))
    draw.text((width - 235, 17), f"ALT {max(0, state.altitude_ft):.0f} FT", font=font, fill=(255, 255, 255))
    draw.rectangle((0, height - 94, width, height), fill=(12, 20, 31))
    draw.text((22, height - 77), f"{state.speed_kts:03.0f} KT", font=font, fill=(255, 255, 255))
    draw.text((190, height - 77), f"{state.fpm:+.0f} FPM", font=font, fill=(255, 255, 255))
    draw.text((360, height - 77), f"THR {state.throttle}%", font=font, fill=(255, 255, 255))
    draw.text((520, height - 77), f"FLAPS {state.flaps}", font=font, fill=(255, 255, 255))
    draw.text((665, height - 77), f"GEAR {'DOWN' if state.gear_down else 'UP'}", font=font, fill=(255, 255, 255))
    draw.text((22, height - 48), f"PITCH {state.pitch:+d}   BANK {state.bank:+d}", font=font, fill=(190, 211, 227))
    draw.text((width - 245, height - 48), f"TIME {int(state.elapsed_seconds // 60):02d}:{int(state.elapsed_seconds % 60):02d}", font=font, fill=(190, 211, 227))
    draw.line((width // 2 - 26, horizon - 12, width // 2 + 26, horizon - 12), fill=(255, 235, 130), width=3)
    draw.line((width // 2, horizon - 22, width // 2, horizon - 2), fill=(255, 235, 130), width=3)
    return image


def landing_embed(state):
    from io import BytesIO
    image = landing_visual(state)
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    embed = discord.Embed(title="✈️ herald · live landing simulator", color=discord.Color.blurple())
    embed.description = f"**{state.message.upper()}**\n{state.distance_nm:.2f} NM remaining · runway 09"
    embed.set_image(url="attachment://landing.png")
    embed.add_field(name="ALTITUDE", value=f"{max(0, round(state.altitude_ft)):,} ft", inline=True)
    embed.add_field(name="AIRSPEED", value=f"{round(state.speed_kts)} kt", inline=True)
    embed.add_field(name="VERTICAL SPEED", value=f"{round(state.fpm):+,} FPM", inline=True)
    if state.finished:
        if state.result == "overshoot":
            verdict = "overshot the runway."
        elif state.result == "short":
            verdict = "came up short."
        elif state.result == "missed":
            verdict = "missed the runway centerline."
        else:
            verdict = "touchdown!"
            if not state.gear_down:
                verdict += " gear was up."
            elif state.touchdown_fpm < -650:
                verdict += " hard landing."
            elif state.touchdown_fpm > -80:
                verdict += " very floaty."
            elif state.speed_kts > 145:
                verdict += " high-speed landing."
            elif state.flaps == 0:
                verdict += " no flaps."
            else:
                verdict += " nice landing!"
        if state.touchdown_fpm is not None:
            embed.add_field(name="TOUCHDOWN FPM", value=f"{state.touchdown_fpm:+,} FPM", inline=True)
        embed.add_field(name="RESULT", value=verdict, inline=False)
        embed.set_footer(text=f"{state.player_name} · flight time {int(state.elapsed_seconds)}s")
    else:
        embed.set_footer(text="arcade simulation · use the controls below")
    return embed, discord.File(buffer, filename="landing.png")


class LandingGameView(discord.ui.View):
    def __init__(self, state):
        super().__init__(timeout=600)
        self.state = state
        for child in self.children:
            child.disabled = state.finished

    async def interaction_check(self, interaction):
        if interaction.user.id != self.state.player_id:
            await interaction.response.send_message("this is someone else's landing challenge.", ephemeral=True)
            return False
        if self.state.finished:
            await interaction.response.send_message("this landing challenge has ended.", ephemeral=True)
            return False
        return True

    async def refresh(self, interaction=None):
        embed, file = landing_embed(self.state)
        view = LandingGameView(self.state)
        if interaction:
            await interaction.response.edit_message(embed=embed, attachments=[file], view=view)
        elif self.state.message_obj:
            await self.state.message_obj.edit(embed=embed, attachments=[file], view=view)

    async def run_clock(self):
        try:
            while not self.state.finished and not self.is_finished():
                await asyncio.sleep(1)
                now = time.monotonic()
                dt = min(2.0, now - self.state.last_update)
                self.state.last_update = now
                self.state.step(dt)
                await self.refresh()
        except (discord.NotFound, discord.HTTPException):
            self.stop()
        except asyncio.CancelledError:
            raise

    async def adjust(self, interaction, control):
        state = self.state
        if control == "throttle_down":
            state.throttle = max(0, state.throttle - 5)
        elif control == "throttle_up":
            state.throttle = min(100, state.throttle + 5)
        elif control == "pitch_down":
            state.pitch = max(-3, state.pitch - 1)
        elif control == "pitch_up":
            state.pitch = min(3, state.pitch + 1)
        elif control == "gear":
            state.gear_down = not state.gear_down
        elif control == "flaps":
            state.flaps = (state.flaps + 1) % 3
        elif control == "bank_left":
            state.bank = max(-2, state.bank - 1)
        elif control == "bank_center":
            state.bank = 0
        elif control == "bank_right":
            state.bank = min(2, state.bank + 1)
        state.message = "controls updated"
        await self.refresh(interaction)

    @discord.ui.button(label="THR -", style=discord.ButtonStyle.secondary, row=0)
    async def throttle_down(self, interaction, button):
        await self.adjust(interaction, "throttle_down")

    @discord.ui.button(label="THR +", style=discord.ButtonStyle.secondary, row=0)
    async def throttle_up(self, interaction, button):
        await self.adjust(interaction, "throttle_up")

    @discord.ui.button(label="PITCH -", style=discord.ButtonStyle.primary, row=0)
    async def pitch_down(self, interaction, button):
        await self.adjust(interaction, "pitch_down")

    @discord.ui.button(label="PITCH +", style=discord.ButtonStyle.primary, row=0)
    async def pitch_up(self, interaction, button):
        await self.adjust(interaction, "pitch_up")

    @discord.ui.button(label="GEAR", style=discord.ButtonStyle.success, row=1)
    async def gear(self, interaction, button):
        await self.adjust(interaction, "gear")

    @discord.ui.button(label="FLAPS", style=discord.ButtonStyle.success, row=1)
    async def flaps(self, interaction, button):
        await self.adjust(interaction, "flaps")

    @discord.ui.button(label="BANK LEFT", style=discord.ButtonStyle.secondary, row=1)
    async def bank_left(self, interaction, button):
        await self.adjust(interaction, "bank_left")

    @discord.ui.button(label="LEVEL", style=discord.ButtonStyle.secondary, row=1)
    async def bank_center(self, interaction, button):
        await self.adjust(interaction, "bank_center")

    @discord.ui.button(label="BANK RIGHT", style=discord.ButtonStyle.secondary, row=1)
    async def bank_right(self, interaction, button):
        await self.adjust(interaction, "bank_right")

    @discord.ui.button(label="END FLIGHT", style=discord.ButtonStyle.danger, row=2)
    async def end_flight(self, interaction, button):
        self.state.finished = True
        self.state.result = "aborted"
        self.state.message = "flight ended"
        await self.refresh(interaction)
        self.stop()


def make_sudoku_solution():
    digits = list(range(1, 10))
    random.shuffle(digits)
    bands = list(range(3))
    random.shuffle(bands)
    rows = [band * 3 + offset for band in bands for offset in random.sample(range(3), 3)]
    stacks = list(range(3))
    random.shuffle(stacks)
    cols = [stack * 3 + offset for stack in stacks for offset in random.sample(range(3), 3)]
    return [[digits[(row * 3 + row // 3 + col) % 9] for col in cols] for row in rows]


def sudoku_solution_count(board, limit=2):
    empty = None
    best_options = None
    for row in range(9):
        for col in range(9):
            if board[row][col] != 0:
                continue
            used = set(board[row])
            used.update(board[index][col] for index in range(9))
            box_row, box_col = row // 3 * 3, col // 3 * 3
            used.update(board[box_row + dr][box_col + dc] for dr in range(3) for dc in range(3))
            options = [digit for digit in range(1, 10) if digit not in used]
            if best_options is None or len(options) < len(best_options):
                empty = (row, col)
                best_options = options
            if not options:
                return 0
    if empty is None:
        return 1
    row, col = empty
    total = 0
    for digit in best_options:
        board[row][col] = digit
        total += sudoku_solution_count(board, limit - total)
        board[row][col] = 0
        if total >= limit:
            return total
    return total


def sudoku_puzzle():
    solution = make_sudoku_solution()
    puzzle = [row[:] for row in solution]
    positions = [(row, col) for row in range(9) for col in range(9)]
    random.shuffle(positions)
    removed = 0
    for row, col in positions:
        if removed >= 45:
            break
        value = puzzle[row][col]
        puzzle[row][col] = 0
        if sudoku_solution_count([line[:] for line in puzzle]) == 1:
            removed += 1
        else:
            puzzle[row][col] = value
    return puzzle, solution


def sudoku_board_text(board):
    lines = []
    for row in range(9):
        if row in (3, 6):
            lines.append("------+-------+------")
        cells = []
        for col in range(9):
            if col in (3, 6):
                cells.append("|")
            cells.append(str(board[row][col]) if board[row][col] else "·")
        lines.append(" ".join(cells))
    return "\n".join(lines)


class SudokuEntryModal(discord.ui.Modal, title="enter a sudoku number"):
    row = discord.ui.TextInput(label="row (1–9)", placeholder="e.g. 4", min_length=1, max_length=1)
    col = discord.ui.TextInput(label="column (1–9)", placeholder="e.g. 7", min_length=1, max_length=1)
    digit = discord.ui.TextInput(label="number (1–9)", placeholder="e.g. 6", min_length=1, max_length=1)

    def __init__(self, game, message):
        super().__init__()
        self.game = game
        self.message = message

    async def on_submit(self, interaction):
        try:
            row = int(self.row.value) - 1
            col = int(self.col.value) - 1
            digit = int(self.digit.value)
            if not (0 <= row < 9 and 0 <= col < 9 and 1 <= digit <= 9):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("use numbers from 1 to 9 for the row, column, and digit.", ephemeral=True)
            return
        if self.game.puzzle[row][col] != 0:
            await interaction.response.send_message("that square is part of the original puzzle and can't be changed.", ephemeral=True)
            return
        for index in range(9):
            if index != col and self.game.board[row][index] == digit:
                await interaction.response.send_message("that number already appears in this row.", ephemeral=True)
                return
            if index != row and self.game.board[index][col] == digit:
                await interaction.response.send_message("that number already appears in this column.", ephemeral=True)
                return
        box_row, box_col = row // 3 * 3, col // 3 * 3
        for dr in range(3):
            for dc in range(3):
                other_row, other_col = box_row + dr, box_col + dc
                if (other_row, other_col) != (row, col) and self.game.board[other_row][other_col] == digit:
                    await interaction.response.send_message("that number already appears in this 3×3 box.", ephemeral=True)
                    return
        self.game.board[row][col] = digit
        await self.message.edit(embed=self.game.embed(), view=SudokuGameView(self.game))
        await interaction.response.send_message("number added to your puzzle.", ephemeral=True)


class SudokuGame:
    def __init__(self, player_id, player_name):
        self.player_id = player_id
        self.player_name = player_name
        self.puzzle, self.solution = sudoku_puzzle()
        self.board = [row[:] for row in self.puzzle]

    def embed(self):
        filled = sum(value != 0 for row in self.board for value in row)
        embed = discord.Embed(title="herald · sudoku", description=f"{chr(96)*3}text\n{sudoku_board_text(self.board)}\n{chr(96)*3}", color=discord.Color.blurple())
        embed.add_field(name="progress", value=f"{filled}/81 cells filled", inline=True)
        embed.add_field(name="how to play", value="use **enter number** and provide a row, column, and digit. rows and columns are numbered 1–9.", inline=False)
        return embed


class SudokuGameView(discord.ui.View):
    def __init__(self, game):
        super().__init__(timeout=1800)
        self.game = game

    async def interaction_check(self, interaction):
        if interaction.user.id != self.game.player_id:
            await interaction.response.send_message("this is someone else's sudoku.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="enter number", style=discord.ButtonStyle.primary)
    async def enter_number(self, interaction, button):
        await interaction.response.send_modal(SudokuEntryModal(self.game, interaction.message))

    @discord.ui.button(label="check progress", style=discord.ButtonStyle.success)
    async def check_progress(self, interaction, button):
        if all(self.game.board[row][col] == self.game.solution[row][col] for row in range(9) for col in range(9)):
            await interaction.response.edit_message(content=f"solved! excellent work, {self.game.player_name} :>", embed=self.game.embed(), view=None)
            self.stop()
        else:
            filled = sum(value != 0 for row in self.game.board for value in row)
            errors = sum(self.game.board[row][col] != 0 and self.game.board[row][col] != self.game.solution[row][col] for row in range(9) for col in range(9))
            await interaction.response.send_message(f"{filled}/81 cells filled · {errors} incorrect number(s). you can edit any square you filled in.", ephemeral=True)

    @discord.ui.button(label="give up", style=discord.ButtonStyle.danger)
    async def give_up(self, interaction, button):
        for row in range(9):
            self.game.board[row] = self.game.solution[row][:]
        await interaction.response.edit_message(content="here's the completed solution.", embed=self.game.embed(), view=None)
        self.stop()


def build_command_tree(bot, generate_ai_response):
    
    automate_group = app_commands.Group(name="automate", description="Create automations from plain English")
    automations_group = app_commands.Group(name="automations", description="Manage this server's automations")
    permissions_group = app_commands.Group(name="permissions", description="Manage delegated Herald access")
    game_group = app_commands.Group(name="game", description="Play quick games with Herald")
    role_permissions_group = app_commands.Group(name="role-permissions", description="Manage Discord role permissions")

    @bot.tree.command(name="setup", description="Open the guided welcome and verification setup")
    async def setup(interaction: discord.Interaction):
        if interaction.guild is None or not can_manage(interaction.guild, interaction.user):
            await interaction.response.send_message("you need server management permission to open setup.", ephemeral=True)
            return
        await interaction.response.send_message(
            "choose the role new members should receive and the channel where Herald should welcome them.",
            view=SetupWizardView(interaction.guild),
            ephemeral=True,
        )

    @automate_group.command(name="request", description="Describe an automation in normal language")
    @app_commands.describe(request="What should happen, and when?")
    async def automate_request(interaction: discord.Interaction, request: str):
        if interaction.guild is None or not has_automation_access(interaction.guild, interaction.user):
            await interaction.response.send_message("you don't have permission to create automations in this server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            plan = await plan_from_request(interaction.guild, request, generate_ai_response)
            await interaction.followup.send(embed=plan_embed(plan), view=AutomationConfirmationView(interaction.guild.id, interaction.user.id, plan), ephemeral=True)
        except Exception as exc:
            await interaction.followup.send(f"i couldn't create that preview: {str(exc)[:700]}", ephemeral=True)

    @automations_group.command(name="list", description="List this server's saved automations")
    async def automations_list(interaction: discord.Interaction):
        if interaction.guild is None or not has_automation_access(interaction.guild, interaction.user):
            await interaction.response.send_message("you don't have permission to view server automations.", ephemeral=True)
            return
        items = guild_config(interaction.guild.id)["automations"]
        if not items:
            await interaction.response.send_message("there aren't any automations set up yet. try /setup or /automate request.", ephemeral=True)
            return
        lines = [f"{item['id']} · {item['name']} · {item['trigger']} · {'on' if item.get('enabled') else 'paused'}" for item in items[:12]]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @automations_group.command(name="edit", description="Edit an automation using a new plain-English request")
    @app_commands.describe(automation_id="The automation ID to replace", request="How the automation should work after the edit")
    async def automations_edit(interaction: discord.Interaction, automation_id: str, request: str):
        if interaction.guild is None or not has_automation_access(interaction.guild, interaction.user):
            await interaction.response.send_message("you don't have permission to edit automations.", ephemeral=True)
            return
        if get_automation(interaction.guild, automation_id) is None:
            await interaction.response.send_message("i couldn't find that automation ID.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            plan = await plan_from_request(interaction.guild, request, generate_ai_response)
            await interaction.followup.send(
                "review the replacement plan. the current automation stays active unless you confirm.",
                embed=plan_embed(plan),
                view=AutomationConfirmationView(interaction.guild.id, interaction.user.id, plan, replace_id=automation_id),
                ephemeral=True,
            )
        except Exception as exc:
            await interaction.followup.send(f"i couldn't prepare that edit: {str(exc)[:700]}", ephemeral=True)

    async def change_automation(interaction, automation_id, mode):
        if interaction.guild is None or not has_automation_access(interaction.guild, interaction.user):
            await interaction.response.send_message("you don't have permission to manage automations.", ephemeral=True)
            return
        item = get_automation(interaction.guild, automation_id)
        if item is None:
            await interaction.response.send_message("i couldn't find that automation ID.", ephemeral=True)
            return
        if mode == "delete":
            guild_config(interaction.guild.id)["automations"].remove(item)
            audit_event(interaction.guild.id, interaction.user.id, "automation_deleted", f"deleted {item['name']} ({item['id']})")
            await interaction.response.send_message(f"deleted {item['name']}.", ephemeral=True)
            return
        item["enabled"] = mode == "resume"
        audit_event(interaction.guild.id, interaction.user.id, "automation_resumed" if item["enabled"] else "automation_paused", f"{item['name']} ({item['id']})")
        await interaction.response.send_message(f"{item['name']} is now {'enabled' if item['enabled'] else 'paused'}.", ephemeral=True)

    @automations_group.command(name="pause", description="Pause an automation")
    async def automations_pause(interaction: discord.Interaction, automation_id: str):
        await change_automation(interaction, automation_id, "pause")

    @automations_group.command(name="resume", description="Resume an automation")
    async def automations_resume(interaction: discord.Interaction, automation_id: str):
        await change_automation(interaction, automation_id, "resume")

    @automations_group.command(name="delete", description="Delete an automation")
    async def automations_delete(interaction: discord.Interaction, automation_id: str):
        await change_automation(interaction, automation_id, "delete")

    @automations_group.command(name="test", description="Test an automation's message actions")
    async def automations_test(interaction: discord.Interaction, automation_id: str):
        if interaction.guild is None or not has_automation_access(interaction.guild, interaction.user):
            await interaction.response.send_message("you don't have permission to test automations.", ephemeral=True)
            return
        item = get_automation(interaction.guild, automation_id)
        if item is None:
            await interaction.response.send_message("i couldn't find that automation ID.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await execute_actions(interaction.guild, interaction.user, item, test=True)
        audit_event(interaction.guild.id, interaction.user.id, "automation_tested", f"{item['name']} ({item['id']})")
        await interaction.followup.send("test finished. Role changes are skipped during tests.", ephemeral=True)

    @permissions_group.command(name="grant", description="Give a member a Herald permission")
    @app_commands.describe(user="The member to authorize", scope="What they can do")
    @app_commands.choices(scope=[
        app_commands.Choice(name="Use delegated commands", value="commands"),
        app_commands.Choice(name="Create and manage automations", value="automation"),
        app_commands.Choice(name="Full Herald management", value="admin"),
    ])
    async def permissions_grant(interaction: discord.Interaction, user: discord.Member, scope: app_commands.Choice[str]):
        if interaction.guild is None or not (is_owner(interaction.guild, interaction.user) or is_superuser(interaction.user)):
            await interaction.response.send_message("only the server owner or a Herald superuser can grant Herald permissions.", ephemeral=True)
            return
        if user.bot or user.id == interaction.guild.owner_id:
            await interaction.response.send_message("choose a non-bot member other than the server owner.", ephemeral=True)
            return
        grant_permission(interaction.guild.id, user.id, scope.value, interaction.user.id)
        await interaction.response.send_message(f"{user.mention} now has {scope.name} access.", ephemeral=True)

    @permissions_group.command(name="revoke", description="Remove a member's Herald permission")
    @app_commands.describe(user="The member to de-authorize", scope="The permission to remove")
    @app_commands.choices(scope=[
        app_commands.Choice(name="Use delegated commands", value="commands"),
        app_commands.Choice(name="Create and manage automations", value="automation"),
        app_commands.Choice(name="Full Herald management", value="admin"),
    ])
    async def permissions_revoke(interaction: discord.Interaction, user: discord.Member, scope: app_commands.Choice[str]):
        if interaction.guild is None or not (is_owner(interaction.guild, interaction.user) or is_superuser(interaction.user)):
            await interaction.response.send_message("only the server owner or a Herald superuser can change Herald permissions.", ephemeral=True)
            return
        revoke_permission(interaction.guild.id, user.id, scope.value, interaction.user.id)
        await interaction.response.send_message(f"removed {scope.name} access from {user.mention}.", ephemeral=True)

    @permissions_group.command(name="list", description="Show delegated Herald permissions")
    async def permissions_list(interaction: discord.Interaction):
        if interaction.guild is None or not can_manage(interaction.guild, interaction.user):
            await interaction.response.send_message("you need server management permission to view this.", ephemeral=True)
            return
        entries = guild_config(interaction.guild.id)["permissions"]
        if not entries:
            await interaction.response.send_message("no delegated permissions have been granted.", ephemeral=True)
            return
        lines = [f"<@{user_id}> · {', '.join(scopes)}" for user_id, scopes in entries.items()]
        await interaction.response.send_message("\n".join(lines[:25]), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name="audit", description="View recent Herald configuration and automation actions")
    async def audit(interaction: discord.Interaction):
        if interaction.guild is None or not can_manage(interaction.guild, interaction.user):
            await interaction.response.send_message("you need server management permission to view the audit log.", ephemeral=True)
            return
        entries = list(reversed(guild_config(interaction.guild.id).get("audit_log", [])[-6:]))
        if not entries:
            await interaction.response.send_message("there are no Herald audit entries for this server yet.", ephemeral=True)
            return
        lines = [
            f"<t:{entry['timestamp']}:R> · <@{entry['actor_id']}> · {entry['event'][:40]}: {entry['details'][:90]}"
            for entry in entries
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name="template", description="Enable or disable a ready-made server automation")
    @app_commands.describe(name="The template to change", channel="Where Herald should post alerts", days="Inactivity threshold in days")
    @app_commands.choices(name=[
        app_commands.Choice(name="Enable anti-spam alerts", value="anti_spam"),
        app_commands.Choice(name="Enable inactivity alerts", value="inactivity"),
        app_commands.Choice(name="Enable goodbye messages", value="goodbye"),
        app_commands.Choice(name="Disable anti-spam alerts", value="disable_anti_spam"),
        app_commands.Choice(name="Disable inactivity alerts", value="disable_inactivity"),
    ])
    async def template(interaction: discord.Interaction, name: app_commands.Choice[str], channel: discord.TextChannel | None = None, days: app_commands.Range[int, 1, 365] = 14):
        if interaction.guild is None or not can_manage(interaction.guild, interaction.user):
            await interaction.response.send_message("you need server management permission to change templates.", ephemeral=True)
            return
        config = guild_config(interaction.guild.id)
        if name.value == "disable_anti_spam":
            config["anti_spam"]["enabled"] = False
            audit_event(interaction.guild.id, interaction.user.id, "template_disabled", "anti-spam alerts")
            await interaction.response.send_message("anti-spam alerts are off.", ephemeral=True)
            return
        if name.value == "disable_inactivity":
            config["inactivity"]["enabled"] = False
            audit_event(interaction.guild.id, interaction.user.id, "template_disabled", "inactivity alerts")
            await interaction.response.send_message("inactivity alerts are off.", ephemeral=True)
            return
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message("choose a text channel for this template.", ephemeral=True)
            return
        if not target.permissions_for(interaction.guild.me).send_messages:
            await interaction.response.send_message("Herald cannot send messages in that channel.", ephemeral=True)
            return
        if name.value == "anti_spam":
            config["anti_spam"] = {"enabled": True, "channel_id": target.id, "threshold": 6, "window_seconds": 7}
            audit_event(interaction.guild.id, interaction.user.id, "template_enabled", f"anti-spam alerts in channel {target.id}")
            await interaction.response.send_message(f"anti-spam alerts are on. Herald will warn after 6 messages in 7 seconds in {target.mention}; it won't delete or punish members.", ephemeral=True)
        elif name.value == "inactivity":
            config["inactivity"] = {"enabled": True, "channel_id": target.id, "days": days, "notified": []}
            audit_event(interaction.guild.id, interaction.user.id, "template_enabled", f"inactivity alerts in channel {target.id}; threshold {days} days")
            await interaction.response.send_message(f"inactivity alerts are on. Herald will post in {target.mention} after {days} days without a message.", ephemeral=True)
        else:
            plan = validate_plan(interaction.guild, {
                "name": "goodbye message",
                "trigger": "member_leave",
                "actions": [{"type": "send_message", "channel": str(target.id), "message": "goodbye {member}, take care!", "mention_member": False}],
            })
            item = save_automation(interaction.guild.id, plan, interaction.user.id)
            await interaction.response.send_message(f"goodbye messages enabled in {target.mention} ({item['id']}).", ephemeral=True)

    @bot.tree.command(name="schedule", description="Schedule an announcement using an ISO date and time")
    @app_commands.describe(channel="Where to post", time_utc="ISO date and time with timezone, e.g. 2026-12-01T18:30:00+00:00", message="Announcement text")
    async def schedule(interaction: discord.Interaction, channel: discord.TextChannel, time_utc: str, message: str):
        if interaction.guild is None or not can_manage(interaction.guild, interaction.user):
            await interaction.response.send_message("you need server management permission to schedule announcements.", ephemeral=True)
            return
        if not channel.permissions_for(interaction.guild.me).send_messages:
            await interaction.response.send_message("Herald cannot send messages in that channel.", ephemeral=True)
            return
        try:
            run_at = datetime.fromisoformat(time_utc.replace("Z", "+00:00"))
            if run_at.tzinfo is None:
                raise ValueError("timezone is required")
            timestamp = int(run_at.astimezone(timezone.utc).timestamp())
        except ValueError:
            await interaction.response.send_message("use an ISO date and time with a timezone, such as 2026-12-01T18:30:00+00:00.", ephemeral=True)
            return
        if timestamp <= int(time.time()) or timestamp > int(time.time()) + 366 * 86400:
            await interaction.response.send_message("choose a future time within the next year.", ephemeral=True)
            return
        if not message.strip() or len(message) > 1800 or "@everyone" in message or "@here" in message:
            await interaction.response.send_message("the announcement must be 1–1800 characters and cannot use mass mentions.", ephemeral=True)
            return
        schedule_id = uuid.uuid4().hex[:8]
        DATA["scheduled"].append({
            "id": schedule_id,
            "guild_id": interaction.guild.id,
            "channel_id": channel.id,
            "run_at": timestamp,
            "message": message.strip(),
            "attempts": 0,
        })
        audit_event(interaction.guild.id, interaction.user.id, "announcement_scheduled", f"schedule {schedule_id} in channel {channel.id} at {timestamp}")
        await interaction.response.send_message(f"announcement scheduled for <t:{timestamp}:F> in {channel.mention}.", ephemeral=True)

    @bot.tree.command(name="status", description="Check Herald's server permissions and feature status")
    async def status(interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("use this command inside a server.", ephemeral=True)
            return
        me = interaction.guild.me
        permissions = me.guild_permissions if me else None
        config = guild_config(interaction.guild.id)
        automation_count = len(config["automations"])
        enabled_count = sum(1 for item in config["automations"] if item.get("enabled"))
        embed = discord.Embed(title="Herald · server status", color=discord.Color.blurple())
        embed.add_field(name="Automations", value=f"{enabled_count} enabled / {automation_count} total", inline=True)
        embed.add_field(name="Anti-spam", value="on" if config["anti_spam"].get("enabled") else "off", inline=True)
        embed.add_field(name="Inactivity alerts", value="on" if config["inactivity"].get("enabled") else "off", inline=True)
        embed.add_field(name="Manage Roles", value="available" if permissions and permissions.manage_roles else "missing", inline=True)
        embed.add_field(name="View Channels", value="available" if permissions and permissions.view_channel else "missing", inline=True)
        embed.add_field(name="Send Messages", value="available" if permissions and permissions.send_messages else "missing", inline=True)
        embed.set_footer(text="Herald 4.3.0")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @bot.tree.command(name="command", description="Use a delegated, non-destructive Herald command")
    @app_commands.describe(action="The action to run")
    @app_commands.choices(action=[
        app_commands.Choice(name="Ping", value="ping"),
        app_commands.Choice(name="Server status", value="status"),
        app_commands.Choice(name="List automations", value="automations"),
    ])
    async def delegated_command(interaction: discord.Interaction, action: app_commands.Choice[str]):
        if interaction.guild is None or not has_access(interaction.guild, interaction.user, "commands"):
            await interaction.response.send_message("the server owner hasn't granted you delegated command access.", ephemeral=True)
            return
        if action.value == "ping":
            await interaction.response.send_message(f"pong · {round(bot.latency * 1000)}ms", ephemeral=True)
        elif action.value == "status":
            config = guild_config(interaction.guild.id)
            enabled = sum(1 for item in config["automations"] if item.get("enabled"))
            await interaction.response.send_message(f"Herald has {enabled} enabled automation(s) in this server.", ephemeral=True)
        else:
            items = guild_config(interaction.guild.id)["automations"]
            lines = [f"{item['id']} · {item['name']} · {'on' if item.get('enabled') else 'paused'}" for item in items[:20]]
            await interaction.response.send_message("\n".join(lines) if lines else "no automations are configured.", ephemeral=True)

    trivia_questions = [
        {"question": "Which planet has the most prominent ring system?", "options": ["Mars", "Saturn", "Venus", "Mercury"], "answer": 1, "explanation": "Saturn's rings are the most prominent in our solar system."},
        {"question": "What is the largest ocean on Earth?", "options": ["Atlantic", "Indian", "Pacific", "Arctic"], "answer": 2, "explanation": "The Pacific Ocean is the largest."},
        {"question": "Which language is primarily used to style web pages?", "options": ["HTML", "CSS", "SQL", "Bash"], "answer": 1, "explanation": "CSS controls the presentation and layout of web pages."},
        {"question": "What is the chemical symbol for gold?", "options": ["Ag", "Gd", "Au", "Go"], "answer": 2, "explanation": "Gold's chemical symbol is Au."},
        {"question": "How many sides does a hexagon have?", "options": ["5", "6", "7", "8"], "answer": 1, "explanation": "A hexagon has six sides."},
    ]
    riddles = [
        ("i have keys but no locks, space but no room, and you can enter but not go inside. what am i?", "a keyboard"),
        ("the more you take, the more you leave behind. what am i?", "footsteps"),
        ("what has a face and two hands but no arms or legs?", "a clock"),
        ("what gets wetter the more it dries?", "a towel"),
    ]
    choices = [
        ("be able to fly anywhere", "be able to breathe underwater"),
        ("explore space for a week", "explore the deepest ocean for a week"),
        ("have a pause button for time", "have a rewind button for time"),
        ("live in a giant treehouse", "live in an underwater house"),
    ]

    @game_group.command(name="trivia", description="Start a quick multiple-choice trivia question")
    async def game_trivia(interaction: discord.Interaction):
        question = random.choice(trivia_questions)
        embed = discord.Embed(title="herald · trivia", description=question["question"], color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed, view=TriviaView(question))

    @game_group.command(name="chess", description="Play a game of chess against Herald")
    async def game_chess(interaction: discord.Interaction):
        await interaction.response.send_message(**chess_game_start_payload(interaction.user, generate_ai_response))

    @game_group.command(name="checkers", description="Play checkers against Herald")
    async def game_checkers(interaction: discord.Interaction):
        board = [["" for _ in range(8)] for _ in range(8)]
        for row in range(3):
            for col in range(8):
                if (row + col) % 2 == 1:
                    board[row][col] = "b"
        for row in range(5, 8):
            for col in range(8):
                if (row + col) % 2 == 1:
                    board[row][col] = "r"
        view = CheckersGameView(board, interaction.user.id, interaction.user.display_name)
        await interaction.response.send_message(
            content="you play red and move first. captures are mandatory; multi-jumps are handled automatically.",
            embed=checkers_embed(board, interaction.user.display_name, "your turn"),
            view=view,
        )

    @game_group.command(name="sudoku", description="Start a new sudoku puzzle")
    async def game_sudoku(interaction: discord.Interaction):
        game = SudokuGame(interaction.user.id, interaction.user.display_name)
        await interaction.response.send_message(embed=game.embed(), view=SudokuGameView(game))

    @game_group.command(name="landing", description="Fly a real-time visual landing challenge")
    async def game_landing(interaction: discord.Interaction):
        state = LandingGameState(interaction.user.id, interaction.user.display_name)
        view = LandingGameView(state)
        embed, file = landing_embed(state)
        await interaction.response.send_message(
            content="the approach is live. adjust your controls as the runway gets closer.",
            embed=embed,
            file=file,
            view=view,
        )
        state.message_obj = await interaction.original_response()
        state.task = asyncio.create_task(view.run_clock())

    @game_group.command(name="riddle", description="Get a riddle and reveal its answer when ready")
    async def game_riddle(interaction: discord.Interaction):
        prompt, answer = random.choice(riddles)
        embed = discord.Embed(title="herald · riddle", description=prompt, color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed, view=RiddleView(answer))

    @game_group.command(name="would-you-rather", description="Start a quick Would You Rather")
    async def game_would_you_rather(interaction: discord.Interaction):
        first, second = random.choice(choices)
        embed = discord.Embed(title="herald · would you rather", description=f"**A:** {first}\n\n**B:** {second}\n\npick one below.", color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed, view=WouldYouRatherView(first, second))

    role_permission_choices = [
        app_commands.Choice(name="Manage Messages", value="manage_messages"),
        app_commands.Choice(name="Manage Channels", value="manage_channels"),
        app_commands.Choice(name="Manage Roles", value="manage_roles"),
        app_commands.Choice(name="Manage Webhooks", value="manage_webhooks"),
        app_commands.Choice(name="Manage Threads", value="manage_threads"),
        app_commands.Choice(name="Manage Nicknames", value="manage_nicknames"),
        app_commands.Choice(name="View Audit Log", value="view_audit_log"),
        app_commands.Choice(name="Moderate Members", value="moderate_members"),
        app_commands.Choice(name="Kick Members", value="kick_members"),
        app_commands.Choice(name="Ban Members", value="ban_members"),
        app_commands.Choice(name="Manage Events", value="manage_events"),
        app_commands.Choice(name="Manage Server", value="manage_guild"),
        app_commands.Choice(name="Administrator", value="administrator"),
    ]

    @role_permissions_group.command(name="set", description="Enable or disable a permission for a role")
    @app_commands.describe(role="The role to edit", permission="The Discord permission", enabled="Whether the permission should be enabled")
    @app_commands.choices(permission=role_permission_choices)
    async def role_permission_set(
        interaction: discord.Interaction,
        role: discord.Role,
        permission: app_commands.Choice[str],
        enabled: bool,
    ):
        guild = interaction.guild
        if guild is None or not (is_owner(guild, interaction.user) or is_superuser(interaction.user)):
            await interaction.response.send_message("only the server owner or a Herald superuser can edit role permissions.", ephemeral=True)
            return
        me = guild.me
        if role.is_default() or role.managed:
            await interaction.response.send_message("that role is managed by Discord or is the @everyone role, so i can't edit it here.", ephemeral=True)
            return
        if me is None or not me.guild_permissions.manage_roles:
            await interaction.response.send_message("i need the Manage Roles permission to edit role permissions.", ephemeral=True)
            return
        if role >= me.top_role:
            await interaction.response.send_message(f"my highest role must be above **{role.name}**.", ephemeral=True)
            return
        try:
            changed_channels, failed_channels = await update_role_permission(
                guild,
                role,
                permission.value,
                enabled,
                f"Herald role permission change requested by {interaction.user.id}",
            )
            audit_event(guild.id, interaction.user.id, "role_permission_changed", f"{role.name} ({role.id}): {permission.value}={'on' if enabled else 'off'}")
            extra = ""
            if permission.value == "manage_messages":
                extra = f" cleared {changed_channels} channel override(s)."
                if failed_channels:
                    extra += " failed to update: " + ", ".join(failed_channels[:8]) + "."
            await interaction.response.send_message(
                f"done. **{permission.name}** is now {'enabled' if enabled else 'disabled'} for **{role.name}**.{extra}",
                ephemeral=True,
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(f"discord wouldn't let me edit that role: {str(exc)[:450]}", ephemeral=True)

    bot.tree.add_command(automate_group)
    bot.tree.add_command(automations_group)
    bot.tree.add_command(permissions_group)
    bot.tree.add_command(game_group)
    bot.tree.add_command(role_permissions_group)


def install_herald_admin(bot, generate_ai_response, super_users=None):
    SUPER_USERS.clear()
    SUPER_USERS.update(int(user_id) for user_id in (super_users or []))
    load_data()
    if bot.tree.get_command("setup") is None:
        build_command_tree(bot, generate_ai_response)

    async def ready_listener():
        await start_maintenance(bot)

    async def join_listener(member):
        await member_join_event(bot, member)

    async def leave_listener(member):
        await member_leave_event(bot, member)

    bot.add_listener(ready_listener, "on_ready")
    bot.add_listener(join_listener, "on_member_join")
    bot.add_listener(leave_listener, "on_member_remove")
    bot.add_listener(message_tracking, "on_message")