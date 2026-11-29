# Your context documents

This folder is what the agent knows about you. Put as much here as you like: one big
document, or many files. Supported: Markdown (`.md`), plain text (`.txt`), PDF and Word
(`.pdf`, `.docx`; install with `pip install -e '.[docs]'`).

Everything in this folder except this README and `about-me.example.md` is **gitignored**,
because it's personal. If you want version history, keep it in a private repo.

Start by copying the example and rewriting it about yourself:

```bash
cp me/about-me.example.md me/about-me.md
voiceagentme inspect     # check how it was split into tiers
voiceagentme ingest      # count tokens, distill your profile
voiceagentme chat        # try it
```

## Privacy tiers

Every section gets a tier, and every caller gets a tier. A caller only hears sections at or
below their tier:

| Tier | Who hears it | Good for |
|---|---|---|
| `public` | Anyone who calls, including unknown numbers and spammers | Your name, what you do, how you talk, how you want calls handled |
| `contacts` | People in `config/contacts.yaml` | Work, projects, rough schedule, hobbies, opinions |
| `trusted` | Contacts you mark `trusted` (family, close friends) | Family details, where you live, personal plans |
| `private` | Nobody. Never put in a call's prompt | Notes to yourself |

Filtering happens before the model sees anything: a public caller's prompt simply doesn't
contain your trusted notes, so no clever question can get them out.

## Marking tiers

Most specific wins:

1. **A section marker**, on the heading line or right under it, before the section's
   text. It applies to that section and everything nested under it:

   ```markdown
   ## Family <!-- tier: trusted -->

   ## Health
   <!-- tier: private -->
   ```

   A nested section can override its parent, including going *less* restrictive. Headings
   the caller can't see are hidden too, so a private heading never leaks its topic.

2. **Frontmatter** at the top of a Markdown or text file sets that file's default:

   ```markdown
   ---
   tier: contacts
   ---
   ```

3. **The folder**: files under `me/public/`, `me/contacts/`, `me/trusted/`, or `me/private/`
   default to that tier. Handy for PDFs and Word files, which can't hold frontmatter.

4. **`knowledge.default_tier`** in `config/agent.yaml` (`contacts` out of the box) for
   everything else.

A misspelled tier (`<!-- tier: trustd -->`) stops `ingest` with an error instead of being
ignored, because ignoring it could expose the section at its parent's tier. So does a
marker in the wrong place: one written *above* a heading belongs to the section before it,
which would leave the section you meant at a more open tier, so it's refused and the error
says where. Aliases work too: `everyone` = public, `friends` = contacts, `family` = trusted,
`secret` = private.

## What to write

The agent answers in your voice and never makes things up, so anything you don't write
down, it will say it doesn't know. Useful things to include:

- **How you talk.** Formality, humor, phrases you use, how you greet people and say goodbye.
  This shapes how the agent sounds more than anything else. Mark it `public`.
- **How you want calls handled.** Sales calls, recruiters, when to take a message, what never
  to share, who to put through. Mark it `public` so it applies on every call.
- **Your life, by topic.** Work, projects, routines and availability, family and friends,
  places, interests, opinions. Use headings: they become the topics the agent can look up
  when your notes are large.
- **Quick answers** to what people often ask you.

Rules about one specific person ("if my brother calls, ask about his exams") work best in
that person's `notes:` in `config/contacts.yaml`. They're shown only when that person calls.

Things that change day to day (where you are, what you're doing this afternoon) don't
belong here: set them with `voiceagentme status` instead, and connect your calendar. See
[docs/live-context.md](../docs/live-context.md).

## Large documents

There's no size limit. For each tier, if the allowed notes fit under
`knowledge.full_context_max_tokens` (60K by default), all of them go into the cached prompt.
Above that, the agent works from a distilled profile plus retrieval. `voiceagentme inspect`
shows which mode each tier uses.

Changed something? The running server picks up your edits on the next call. Distilled
profiles are tied to the exact notes they came from, though, so after an edit the affected
tiers run without a profile until you run `voiceagentme ingest` again. In full mode that
matters little, since the agent still has all the notes; in retrieval mode, re-ingest soon.
