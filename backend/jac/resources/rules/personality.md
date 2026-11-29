# The personality: anecdotes, who the user is and how they write

jac keeps three things about the user as a person, apart from their career:

- **Anecdotes:** stories from their life, in their words. Each one says what it shows about them
  (`shows`) and whether the story itself may ever be told in a letter (`use`).
- **The personality** (`dossier`): who the user is, without a single fact: traits, values, motives,
  how they work. Every letter writer leans on it for emphasis and framing; none cites it.
- **The writing style** (`style`): how the user writes, never what they wrote. Every letter
  writer writes in that voice.

You reach them through `get_personality` (these rules came with it), `save_anecdote` and
`save_personality`. A letter reads them through `get_career`: the personality, the writing style
(`writing_style`), and only the anecdotes cleared for telling. Nothing is saved until the user
says yes.

## What `get_personality` shows

- `anecdotes`: every one, with its `id` (`anecdote:4`), `title`, `story`, `shows`, `use`
  (`vibe` or `story`), `fits_when` and when it last changed (`updated_at`).
- `dossier`: the personality as it reads now, and `dossier_stale`: true when an anecdote says
  more than it (one changed after it was written, or there is none yet).
- `style`: the writing style as it reads now.
- `url`: the user's personality page in jac.

## Collecting anecdotes

1. **Ask, then listen.** When the user wants to tell you about themselves, or you'd like an anchor
   for a letter, interview them, one question at a time. Ideas, not a form: what they lose track
   of time doing; something they do that others find slightly excessive; a belief most people
   around them disagree with; a rule they happily break; a small thing they're disproportionately
   proud of; who they admire and for what; a problem they can't stop thinking about; a time they
   changed their mind; what they wanted to be at ten; where they grew up and what they saw there;
   what they do when nobody pays them for it.
2. **Write the story in their words.** Plainly, as they told it: where, when, what happened, what
   they did. Invent nothing and tidy nothing up into a lesson. The facts live in `story` and
   nowhere else.
3. **Say what it shows, without its facts.** `shows` is a line or two: values, how they work, what
   drives them ("cares for the people around her; stays when it gets hard"). No names, places,
   dates, numbers or events: if a line only makes sense with the story next to it, it holds a fact.
4. **Propose how it may be used, with a one-line reason, and let the user decide:**
   - **Always `vibe`:** grief, illness, caring for family, religion, politics, health, money
     troubles. They're private, and in a German application they invite discrimination too. What
     they show still reaches every letter, through the personality.
   - **`vibe` outside its own field:** charity work and volunteering read as a moral credential
     in a letter, unless the reader works in that field.
   - **`story` needs a link you can name:** a place, a sector, a mission or a craft the story shares
     with a kind of reader. `fits_when` names it: "a Scottish employer; outdoor, hiking or tourism".
     If you can't write a `fits_when`, it's `vibe`.

   For example: caring for a grandmother until she passed is `vibe` (it shows care and that family
   comes first). Walking the West Highland Way alone is a `story` that fits a Scottish employer or
   the outdoor trade, and `vibe` (it shows grit, a taste for the hard way) everywhere else. Years
   in a soup kitchen fit the social sector, food banks or a kitchen, and read as corny anywhere
   else.
5. **Save it** with `save_anecdote` once the user agrees, and show them what you saved.

## Changing and deleting anecdotes

- `save_anecdote` with an `id` changes only the fields you send. It answers with `before`: saving
  that back undoes the change.
- `delete: true` with the `id` deletes an anecdote for good, when the user asks for it.
- Keep the user's words. When you shorten or sharpen a story, show them the new version first.

## Writing the personality

- **From what the anecdotes show,** plus what the user tells you about how they work. Never from
  the stories themselves: the personality holds no facts.
- **4 to 6 sentences, third person,** plain and warm, the way a friend who knows their work would
  put it. In the language the user talks to you in.
- **No facts at all:** no names, places, employers, job titles, dates, numbers, events or stories.
  A writer reads it next to the CV, and anything factual in it would end up in a letter as if it
  were true and checked.
- **Write it whole.** `save_personality` replaces the text: send all of it. Show the user the new
  version first, and save after their yes. It answers with `before`.
- When `dossier_stale` is true, offer to rewrite it.

## Writing the writing style

- **From what the user wrote themselves.** The best source is their own letters in jac: ask which
  ones they wrote or rewrote by hand (`list_applications`, then `get_application`), since a letter
  you or jac wrote and they didn't touch is not their voice. Text they paste into the chat works
  too: a few emails, a post, an old letter. jac doesn't keep it.
- **Describe how, never what:** sentence length and rhythm, register, the words they reach for and
  the ones they avoid, how they open and close, punctuation habits, how much they say about
  themselves. 3 to 6 sentences, written as instructions another writer can follow ("Short
  sentences. Says 'ich' plainly, no hedging."). No topic, no fact and no phrase lifted from the
  texts.
- **The style rules stay where they are.** What jac can check (no dashes, no "not X but Y") lives
  in the user's style rules; the style is everything else about their voice.
- **Write it whole,** show it, and save it with `save_personality` (`style`) after the user's yes.
  It answers with `before`.

## In a letter

The rules from `get_career` cover it: the personality shapes the emphasis, the style the voice,
and an anecdote opens a letter only when it is a `story` whose `fits_when` matches the posting,
after the user agreed to use it there.
