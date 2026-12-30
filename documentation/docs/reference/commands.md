# Command reference

Examples use the default `p;` prefix. Every command also works with `pk;`, `tul;`, or `tup;` in its place, so `pk;front Alex`, `tul;front Alex`, and `tup;front Alex` all mean `p;front Alex`. Every command has a unique one- or two-letter shortcut.

| Command | Shortcut | Purpose |
| --- | --- | --- |
| `help [COMMAND]` | `h` | List every current command, or show usage and aliases for one command. |
| `setup [SYSTEM_NAME] [DESCRIPTION]` | `s` | Create the account's system, with an optional description. |
| `member NAME PREFIX [SUFFIX] [--avatar URL\|--a URL] [DESCRIPTION]` | `m` | Add a member and proxy tag, with an optional avatar and description. |
| `avatar --member MEMBER [URL]\|--form FORM [URL]\|--group GROUP [URL]\|--system [URL]` | `av` | Change a member, form, group, or system avatar. Target shortcuts are `-m`, `-f`, `-g`, and `-s`. Leave out the URL and attach an image if [image uploads](../getting-started/install.md#optional-image-uploads) are enabled. Attached images are uploaded anonymously and **cannot be deleted**; to keep that control, upload at <https://freeimage.host> yourself and give the link. |
| `banner --member MEMBER [URL]\|--form FORM [URL]\|--group GROUP [URL]\|--system [URL]` | `bn` | Change a member, form, group, or system banner. Target shortcuts match `avatar`. Attach an image instead of a URL when uploads are enabled (anonymous and permanent, like `avatar`). |
| `memberproxy MEMBER [PREFIX] [SUFFIX]` | `mt` | Add a member tag, or list tags by omitting the tag. Use `text-a` for a suffix with no prefix. |
| `memberproxy-clear MEMBER` | `mc` | Clear all proxy tags from a member. |
| `alias MEMBER [ALIAS]` | `a` | Set or clear a short selector. |
| `form MEMBER DISPLAY_NAME [PICTURE_URL] [SOMA]` | `f` | Create an alternate presentation. |
| `formproxy FORM [PREFIX] [SUFFIX]` | `ft` | Add a form-specific proxy tag, or list tags by omitting the tag. Use `text-a` for a suffix with no prefix. |
| `formproxy-clear FORM` | `fc` | Clear all proxy tags from a form. |
| `formnickname FORM [NICKNAME]` | `fn` | Set or clear a form nickname. It must be unique in your system, ignoring capitalization. |
| `defaultform MEMBER [FORM_OR_OFF]` | `df` | Set a member's default form, or clear it with `off`. |
| `pronouns MEMBER [PRONOUNS]` | `p` | Set member pronouns, or clear them by omitting the value. |
| `formpronouns FORM [PRONOUNS]` | `fp` | Override form pronouns, or restore inheritance by omitting the value. |
| `systemtag [TAG]` | `st` | Set the tag shown after member and form names, or clear it. |
| `systemtagshow SCOPE on\|off\|default` | `ts` | Set system visibility or a server/channel override. |
| `front [MEMBER_OR_FORM...]` | `fr`, `switch`, `sw` | Show who is fronting, or switch to one or more members or forms. Name several to co-front. |
| `front add\|remove MEMBER_OR_FORM...` | `fr +`, `fr -` | Add or take out co-fronters without replacing the rest. |
| `front out` | `fr clear` | Clear the front. |
| `autoproxy MEMBER\|on\|off` | `ap` | Proxy untagged messages as a member, or as whoever is fronting with `on`; Off by default. |
| `autofront on\|off` | `af` | Make autoproxy follow whoever is fronting, or stop following. |
| `color MEMBER HEX` | `c` | Set a six-digit username color. |
| `edit [-append\|-prepend] NEW_TEXT` | `e` | Edit the proxied message you reply to, or your latest one in this channel. `pk;edit`, `tul;edit`, `tup;edit`, and `tul!edit` also work. See [Edit a proxy](../guides/proxying.md#edit-a-proxy). |
| `reproxy MEMBER_OR_FORM` | `rp` | Repost the proxied message you reply to, or your latest one in this channel, as another member or form. `pk;reproxy`, `tul;reproxy`, `tup;reproxy`, and their `rp` shortcuts also work. See [Change who sent an existing message](../guides/proxying.md#change-who-sent-an-existing-message). |
| `link` | `l` | Create a single-use account connection code. |
| `verify CODE` | `v` | Connect an account using a code. |
| `privacy [system\|front public\|private]`, `privacy member MEMBER public\|private\|hide\|show FIELD...`, `privacy group GROUP public\|private` | `pv` | Choose what the [public API](../guides/public-api.md) shows. Everything starts private. With no arguments, shows the current settings. |
| `token create [read:public\|read:private\|write] [NAME]\|list\|revoke TOKEN_ID\|all` | `tk` | Manage [API tokens](../guides/public-api.md#step-2-create-a-token-optional) for outside tools. `write` tokens can also switch fronts and edit member profiles. Tokens can only be created in a direct message with the bot. |
| `import FORMAT JSON` | `i` | Import PluralKit, Tupperbox, Fishing Bucket, or Plurapack JSON. |
| `export [FORMAT]` | `x` | Export portable metadata. |
| `info [SYSTEM_GROUP_MEMBER_OR_FORM]` | `in`, `view` | Show a system and its groups, a single group, a member, or a form profile. With no argument, shows your own system. |
| `group create\|select\|add\|alias\|avatar\|banner ...` | `g` | Create, select, and edit the active group. |
| `viewinfo [SYSTEM_OR_MEMBER]` | `vi` | Show a system card, then its member cards, or one member card. With no argument, shows your own system. |
| `viewsystem [SYSTEM]` | `vs` | Like `viewinfo`, but only matches systems, never members. With no argument, shows your own system. |
| `viewgroup GROUP` | `vg` | Show one group with every member's ID, color, and description. |
| `viewmembers [SYSTEM]` | `ml` | Show only a system's paginated member cards. |
| `viewmember MEMBER` | `vm` | Show one embedded member card. |
| `deletemember MEMBER` | `dm` | Permanently delete an owned member, their forms, and associated records. |
| `deletesystem` | `ds` | Start confirmation for permanent deletion of all system data. |
| `voice upload MEMBER VOICE_NAME [PLAYBACK]` | `vo` | Upload a named WAV/MP3 custom voice; `list`, `default`, `generic`, `rename`, `delete`, and `settings` subcommands manage it, and `shortcut MEMBER VOICE PREFIX [SUFFIX]` makes one proxy tag speak with a chosen voice. |
| `voiceoff MEMBER` | `of` | Disable speech for a member. |
| `voiceformat MEMBER on\|off [MODE]` | `vf` | Configure semantic speech formatting. |

## Autoproxy and autofront

Both features are Off by default. These settings belong to the system and are
shared by its linked accounts.

- `p;autoproxy MEMBER` (shortcut `p;ap MEMBER`) pins autoproxy to one member
  for untagged, non-command messages. Explicit proxy tags take priority.
- `p;autoproxy on` (also `p;ap on`, `p;autoproxy front`, `p;autofront on`,
  `p;af on`) makes autoproxy follow whoever is fronting now and after every
  front switch. A cleared front pauses it until the next switch.
- `p;autofront off` stops following the front but keeps proxying as the
  member who was fronting.
- `p;autoproxy off` turns autoproxy off completely, including front following.

See [Proxy messages](../guides/proxying.md#autoproxy) for a walkthrough.

## Selector rules

Where a command accepts `MEMBER`, use a stable member ID, full display name, alias, or proxy prefix. Where it accepts `MEMBER_OR_FORM` or `FORM`, a form ID, nickname, or exact display name is also valid.

## Groups

```text
p;group create "NAME" ALIAS
p;group select GROUP
p;group add MEMBER [MEMBER...]
p;group alias NEW_ALIAS
p;group avatar IMAGE_URL
p;group banner IMAGE_URL
```

Creating a group makes it the active group. Use `group select` to choose which
existing group later `group add`, `group alias`, `group avatar`, and `group banner` commands
change. A group selector may be its stable ID, full name, or alias. Quote group
names containing spaces. Member selectors may be stable IDs, full names,
aliases, or proxy prefixes; member names containing spaces must be quoted. The
`g` shortcut supports all of the same operations (for example,
`p;g select GROUP`).

To change any group's avatar or banner without selecting it first, use
`avatar` or `banner` with a group target. It accepts the group's stable ID, name, or alias, and you can
attach an image instead of giving a URL:

```text
p;avatar --group "Friends at Work" https://example.test/group.png
p;av -g work        (with an image attached)
p;banner -g work https://example.test/group-banner.png
```

`info` and `viewgroup` show a group's banner under its cards.

`view` is accepted as a compatibility alias for `info`, and `fronter`,
`switch`, and `sw` are accepted as aliases for `front`. Missing command arguments are
reported in chat with the missing argument and a pointer to the command's help
instead of only producing an operator-side traceback.

## Viewing and deleting data

`info` accepts a system, group, member, or form nickname/name, alias, or stable
ID. Pass a group name, nickname (alias), or ID directly to show only that
group. A system result includes an embed for each group, with its optional
avatar, name, stable ID, and member list. Each listed member includes their
name, ID, pronouns, and proxy tags; the embed's read-more control keeps longer
group lists compact until expanded.

`view` is another name for `info`, so `p;view pals` and `p;info pals` do the
same thing, and `p;view` on its own shows your own system.

Names and aliases only search your own system, so a common name like `Alice`
always means your Alice, never someone else's. A member is found by their
alias or, when they have no alias (or you type the name anyway), by their
plain name; capitals and stray spaces don't matter. Stable IDs work for any
system. If your account isn't connected to a system yet, the bot says so and
explains `link` and `verify`. `viewgroup GROUP` (shortcut `vg`) shows one group in more detail.
It accepts a group's stable ID, name, or alias, like `info` does, and only
matches groups. The first card gives the group's avatar, name, stable ID,
alias, and member count. Each member then gets their own card with their
avatar, name, stable ID, hex color (or `default`), pronouns, proxy tags, and
full description, shown in the member's own color. Large groups continue on
extra pages that you turn with the arrow reactions; on Fluxer the same details
arrive as a few consecutive messages.

`viewinfo` without an argument uses the system connected to your account. A
system ID, or your own system's name, shows that system; a member ID, or a
member name or alias from your own system, shows that member. System results begin with the name, logo, description,
stable ID, and member count. Use the left and right arrow reactions to move
through responsive pages of up to two member embeds. `viewsystem` (shortcut `vs`)
works the same way but only matches systems, so a member name or ID gets "System
not found" instead of a member card. `viewmembers` skips the
system page, while `viewmember` always returns a single member embed. Member
cards include the stable ID, hex color (or `default`), description, default
form, and form names. Forms with pictures have a small linked preview marker.
When a member has no description, their default form's soma description is
shown instead.

The paginator accepts the normal Unicode `⬅️` and `➡️` emoji. A Stoat server
using custom emoji can set `PLURAPACK_PREVIOUS_EMOJI_ID` and
`PLURAPACK_NEXT_EMOJI_ID` to those emoji IDs; both custom and Unicode reactions
are then recognized. Only the person who opened a paginator can change it.

`deletemember` is immediate and also removes every form, current-front entry,
autoproxy selection, and stored proxy attribution associated with that member.
`deletesystem` first sends a warning. Export a private JSON backup if needed,
then reply directly to that warning with the exact ten-character system ID.
An ordinary message, a reply from another account, or a non-matching ID cannot
confirm deletion. Successful system deletion permanently removes every member,
form, owner link, connection code, setting, and proxy attribution in the system.

Quote arguments containing spaces. For example:

```text
p;member "Alex North" [alex]
p;member "Alex North" [alex] --avatar https://example.test/alex.png
p;m "Alex North" [alex] --a https://example.test/alex.png
p;avatar --member abc12 https://example.test/new-avatar.png
p;av -f def34 https://example.test/form-avatar.png
# With image uploads enabled, attach a picture to the message and leave out the URL:
p;avatar --member abc12
p;banner --system https://example.test/system-banner.png
p;bn -m abc12 https://example.test/member-banner.png
p;bn -g work https://example.test/group-banner.png
p;form abc12 "Alex at Sea" https://example.test/alex.png "Blue fins and a long tail."
```

On Stoat, `info`, `viewinfo`, `viewmember`, and `viewgroup` post the banner as a
link in a second message just under the card, and Stoat shows it as an image.
Banners can't go inside the card because Stoat's client doesn't draw images there.
`viewmembers` doesn't post banners, so a long member list doesn't turn into dozens
of messages. On Fluxer, group cards list the banner link next to the avatar.

The final description argument for `setup`, `member`, and `form` consumes the
rest of the message, including line breaks. Quote names and earlier arguments
that contain spaces; use `""` for an omitted suffix or picture when a later
description is present:

```text
p;setup "The Crew" Our shared system
with a multi-line description.
p;member "Alex North" [alex] "" First line
Second line
p;form abc12 "Alex at Sea" "" First line
Second line
```
