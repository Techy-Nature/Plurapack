# Members, aliases, and forms

## Stable identity

Member IDs are permanent five-character selectors. Names and presentation can change without changing the identity used for stored proxy records. Prefer IDs in administrative commands when names might be ambiguous.

## Add an alias

```text
p;alias MEMBER Alex
```

`MEMBER` can be an ID, full name, current alias, or proxy prefix. The alias is a short command selector; ordinary proxied messages continue to display the member's full name. Clear it by omitting the new alias:

```text
p;alias MEMBER
```

Aliases are unique within a system and may contain 1–24 characters without spaces or colons.

## Set pronouns

Give a member the pronouns displayed on their profile and previews:

```text
p;pronouns MEMBER they / them
```

Omit the value to clear it. A form inherits its member's pronouns unless it has
an override of its own:

```text
p;formpronouns FORM_ID she / her
p;formpronouns FORM_ID
```

The second command clears the override and restores inheritance. Pronouns are
profile metadata only and do not affect proxy matching.

## Add a form

A form changes presentation without creating a separate member:

```text
p;form MEMBER "Alex at Sea" https://example.test/alex-sea.png Blue fins and a long tail.
```

The picture and soma are optional. Picture URLs must use HTTP or HTTPS. The bot returns the form's own stable five-character ID.

Give the form its own proxy tag (a prefix, a suffix, or both) to use its presentation
directly, even when that form is not fronting:

```text
p;formproxy FORM_ID sea: :sea
sea: This message uses the sea form. :sea
```

Run `p;memberproxy MEMBER PREFIX [SUFFIX]` or `p;formproxy FORM_ID PREFIX
[SUFFIX]` again to add another tag. Every configured tag selects the same
member or form, and each identity can have up to 100 tags. Write a
suffix-only tag as one word, like `text-a`. Omitting the tag lists all
configured tags. Use `p;memberproxy-clear MEMBER` or
`p;formproxy-clear FORM_ID` to clear the complete list. Tags must be unique
within the system.

## Give a form a nickname

A nickname is a short name you can type instead of the form's ID or full
display name:

```text
p;formnickname FORM_ID sea
p;front sea
```

Like member aliases, a nickname is 1–24 characters without spaces or colons,
and the form's full display name still shows on proxies. Clear it by omitting
the nickname: `p;formnickname FORM_ID`. You can also set it from the dashboard's
**Nickname** field on the selected form.

Nicknames must be unique within your system, ignoring capitalization. A form
nickname can't match:

- any member's name or alias,
- another form's nickname, or
- another form's display name.

Member names and aliases are checked the same way, so a member can't be named
or aliased after an existing form nickname. Other systems can reuse the same
nicknames. When a Plurapack backup is imported and a form's nickname is already
taken, the form is still imported without its nickname and the import reports a
warning.

## Switch the current front

```text
p;front MEMBER
p;front FORM_ID
p;front Nova Kit FORM_ID
```

Selecting a member uses their configured default form, when one exists, and
otherwise uses their base presentation.

Name several members or forms to co-front. Names with spaces go in quotes,
like `p;front "Night Owl" Kit`. The first one listed is the primary fronter,
which autofront follows. To change the front without replacing everyone:

```text
p;front add Kit
p;front remove Nova
p;front out
```

`p;front` on its own shows who is fronting now. The dashboard shows the same
list on the system page, with an Add to front button on each member. Selecting a form switches the member
and form together. When autofront is enabled, untagged proxies use the selected
form's display name and picture. A form ID can also be used when replying to
re-proxy an existing message.

## Make autoproxy follow the front

Autoproxy and autofront are both Off by default. When autoproxy is pinned to
one member with `p;autoproxy MEMBER`, changing the current front leaves it
unchanged.

Run `p;autoproxy on` (or `p;ap on`, `p;autofront on`, `p;af on`) to make
autoproxy use whoever is fronting and follow every later front switch. With
several fronters it uses the first one listed. If
nobody is fronting yet, it starts with the next switch. When the front is a
form, untagged proxies use that form's display name and picture.

`p;autofront off` stops following front changes but keeps proxying as the
member who was fronting. `p;autoproxy off` turns everything off. These settings
are shared across linked system accounts.

See [Autoproxy and autofront](proxying.md#autoproxy) for examples and tag precedence.
