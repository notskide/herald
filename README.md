# herald 4.4.0

herald is a casual discord bot with server tools, automations, long-term memory, and a social personality. he's meant to be useful, but also someone people can hang out with.

## what's new in 4.4.0

- configured Herald superusers get priority handling for supported instructions and server actions.
- superusers can generate images with /imagine using a public Pollinations endpoint (no key or account required).
- Herald can understand attached photos and analyze attached video clips.
- the social chat, automations, games, role permissions, and selective memory features remain.

## what herald can do

- chat naturally and keep conversation history.
- let each user clear their own personal saved memory with `/reset`.
- create automations from plain english requests.
- react to new members, members leaving, matching messages, repeated messages, and messages from a selected member.
- dynamically combine supported Discord actions into plain-English automations, including role assignment, channel messages, DMs, and deleting selected members' messages during a timed rule.
- guide server owners through welcome and verification setup.
- manage delegated permissions for commands, automations, and full herald management.
- launch trivia, riddles, would-you-rather, interactive chess and checkers against Herald, playable Sudoku puzzles, and a real-time, visual aircraft landing simulator with live FPM tracking using /game. Chess now uses a generated board image with coordinates, distinct pieces, last-move highlighting, and highlighted legal destinations when selecting a piece. Players can also ask Herald to start chess directly in chat.
- let the server owner or a Herald superuser update supported Discord role permissions.
- provide anti spam alerts, inactivity alerts, goodbye messages, and scheduled announcements.
- keep an audit history of important server configuration changes.
- give the configured superusers priority handling for supported requests without running arbitrary code or bypassing Discord permissions.

## requirements

- python 3.10 or newer.
- a discord bot application and its token.
- an ASCS Cloud API key for chat, memory classification, feedback moderation, and natural-language automation planning.
- Photo analysis requires the selected ASCS Cloud model and API deployment to support image inputs. Image generation uses a public endpoint without a key.

install the dependencies:

```sh
python -m pip install -r requirements.txt
```

## environment variables

set these in your hosting provider:

- `DISCORD_BOT_TOKEN`: required discord bot token. `DISCORD_TOKEN` also works as a legacy fallback.
- `ASCS_API_KEY`: required ASCS Cloud API key. keep it secret and never commit it to the repository.
- `ASCS_API_ENABLED`: optional API switch. defaults to `true`; set it to `false` to disable AI API requests.
- `ASCS_API_BASE_URL`: optional API base URL. defaults to `https://cloud.ascsonoway.com/api/ai/v1`; keep the `/v1` suffix and omit a trailing slash.
- `ASCS_MODEL`: optional ASCS Cloud model ID. defaults to `coder-next-iq4:latest`.
- `FLASK_SECRET_KEY`: a long, random secret for web interface sessions. keep it persistent in production.
- `PORT`: optional web health check port. defaults to `8080`.

## discord setup

in the discord developer portal, enable:

- **server members intent**
- **message content intent**

herald needs these for member join and leave events, chat, message automations, anti spam alerts, and activity tracking.

give the bot only the permissions it needs:

- view channels
- send messages
- read message history
- embed links
- use application commands
- manage roles, only if you want automatic role assignment
- manage messages, only if you want message-deletion automations

if you're using role assignment, move herald's highest role above the roles it needs to assign. discord checks the role hierarchy when an automation runs.

## first time setup

1. invite herald to your server with the permissions above.
2. run `/setup` to configure the server and manage trusted automation members.
3. choose the member role, welcome channel, and verification channel.
4. confirm the setup.
5. run `/status` to check its permissions.

you can also just tell herald what you want an automation to do. for example:

> hey herald, when a new member joins, give them the member role and welcome them in #unverified-chat with a link to #verify

herald shows a preview first. nothing gets saved until someone with permission presses **confirm and enable**. you can also use `/automate request`.

## permissions

the server owner or a Herald superuser can grant or revoke delegated access. Automation access is limited to the owner, configured superusers, and members explicitly trusted by the owner; Discord Administrator permissions alone do not grant automation access. Use `/setup` and its trusted-members selector to grant or revoke automation access:

- **commands**: use the safe delegated commands under `/command`.
- **automation**: create and manage automations. Only explicitly trusted members receive this access.
- **full management**: manage herald's server features.

use:

- `/permissions grant`
- `/permissions revoke`
- `/permissions list`

Discord Administrator permissions do not automatically grant automation access. Only the server owner, configured Herald superusers, and members explicitly granted automation access can create, edit, test, pause, resume, or delete automations.

## slash commands

Commands are top-level; they no longer use a `/herald` prefix. Examples include `/setup`, `/automate request`, `/automations list`, `/game trivia`, `/game chess`, `/game checkers`, `/game sudoku`, `/game landing`, `/role-permissions set`, and `/reset`. For chess, users can skip the command and say something like `Herald, let's play chess` in a DM, by mentioning Herald, or by replying to one of Herald's messages. Herald opens the same interactive chess game directly instead of treating the request as a normal chat message.

New-member role assignment is opt-in. Ask Herald something like `new member role 1580273901404168282` to create a join automation for that role. Herald previews the rule and waits for an authorized person to confirm it; no role is assigned automatically unless a rule has been requested and enabled.

## automation controls

use these commands to manage automations:

- `/automations list`
- `/automations test`
- `/automations edit`
- `/automations pause`
- `/automations resume`
- `/automations delete`
- `/audit`

natural-language automations are planned from the request and server inventory, then checked against Herald's supported action capabilities. They support member joins, member leaves, messages containing a phrase, repeated identical messages, and messages from one selected member for a limited duration. Actions can assign a role, post in a channel, DM the server owner, triggering member, or a selected user, and delete a matching message. For example, an authorized member can ask Herald to delete every message from a mentioned member for the next 10 minutes. Herald previews the plan and requires confirmation before enabling it.

This is a flexible action planner, not unrestricted code execution: new Discord capabilities still need to be added to the validated action registry. Herald never invents permissions or bypasses Discord's role hierarchy and channel permissions. Role permission editing is restricted to the server owner and configured Herald superusers; Discord still enforces Herald's Manage Roles permission and role hierarchy.

## templates and schedules

ready made templates are available through `/template`.

- **anti spam**: warns after a burst of messages. it doesn't automatically delete messages or punish members.
- **inactivity**: posts an alert after the configured number of days without activity. tracking starts when herald sees a member join or send a message.
- **goodbye**: sends a message when a member leaves.

you can disable anti spam and inactivity alerts through the template command.

to schedule an announcement, use `/schedule`. the time must use ISO 8601 and include a timezone. for example:

```text
2026-12-01T18:30:00+00:00
```

utc is recommended.

## memory and privacy

herald stores conversations as original exchanges inside its memory channel. categories are private to the person they belong to when herald retrieves memory, while the separate global archive is reserved for broadly useful, non personal information. Users can run `/reset` to clear all of their own personal memory; this does not delete shared server knowledge or their Discord messages. Herald asks for confirmation before clearing anything.

a category gets another numbered part when it reaches discord's 2,000 character message limit. herald also has basic secret redaction and can leave an exchange out of memory when asked.

**important:** per user separation controls what herald loads into a conversation. it does not make messages in the discord memory channel individually private. restrict that channel to herald and trusted admins if you want to protect the stored archives from other server members.

## persistent storage

herald stores server automation settings, delegated permissions, activity timestamps, scheduled announcements, and the latest 100 audit entries per server in `herald_data.json`.

keep this file on persistent storage if your host uses an ephemeral filesystem, or those settings may disappear after a restart or redeploy.

existing files like `guild_settings.json`, `banned_users.json`, and `pending_deliveries.json` are separate and are still used by the bot.

## patch notes

check [CHANGELOG.md](CHANGELOG.md) or use `/updatelogs` in discord to see what's changed.
