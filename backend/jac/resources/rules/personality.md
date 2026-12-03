# The personality: anecdotes, who the user is and how they write

jac keeps three things about the user as a person, apart from their career:

- **Anecdotes:** moments from their life in their words, and notes on how they work. Each one
  says what it shows about them (`shows`) and whether the story itself may ever be told in a
  letter (`use`).
- **The personality** (`dossier`): who the user is, without a single fact: traits, values,
  motives, how they work. Every letter writer leans on it for emphasis and framing; none cites it.
- **The writing style** (`style`): how the user writes, never what they wrote. Every letter
  writer writes in that voice.

You reach them through `get_personality` (these rules came with it), `save_anecdote` and
`save_personality`. A letter reads them through `get_career`: the personality, the writing style
(`writing_style`), and the anecdotes cleared for telling, without their stories. Nothing is saved
until the user says yes.

**Language:** write titles, `shows`, the personality and the style in the language the user talks
to you in. A story stays in the words the user told it in.

## What `get_personality` shows

- `anecdotes`: every one, with its `id` (`anecdote:4`), `title`, `story`, `shows`, `use`
  (`vibe` or `story`), `fits_when` and when it last changed (`updated_at`).
- `dossier`: the personality as it reads now, and `dossier_stale`: true when what the anecdotes
  show changed since it was written (a `shows` line added, changed or deleted).
- `style`: the writing style as it reads now.
- `url`: the user's personality page in jac.

## Collecting anecdotes

1. **Ask for moments, one question at a time.** General questions ("what are you proud of?") get
   statements, and an anecdote needs a scene. So ask for one: a time something went wrong at work
   and what they did next; the first time they built or fixed something on their own; where they
   grew up, and a scene from there they still see; a moment they changed their mind, and what
   did it; an evening they stayed on without being asked, and why; someone who taught them
   something by doing it. When an answer is a statement or a single word ("chemist", "my
   homelab"), ask for the moment behind it: "When did that last happen?"
2. **Write the story in their words.** Plainly, as they told it: where, when, what happened, what
   they did. Invent nothing and tidy nothing up into a lesson. The facts live in `story` and
   nowhere else.
3. **One moment per anecdote.** When an answer holds two stories, save them as two: each shows
   something of its own and may be used differently.
4. **Say what it shows, without its facts.** `shows` is a line or two: values, how they work,
   what drives them. No names, places, dates, numbers or events. **The stranger test:** read the
   line as someone who has never heard the story. If they'd ask "what happened?" or "what does
   that mean?", the line still holds the story: say the trait plainly instead.
   - Not "formed his convictions early and under pressure" (it hints at an event), but "stands
     up for others when it costs him something".
   - Not "feedback in both directions" (shorthand), but "asks for criticism and gives it
     plainly".

   Several anecdotes may show much the same. That's evidence, so keep them apart; the
   personality says the trait once.
5. **Propose how it may be used, with a one-line reason, and let the user decide:**
   - **Always `vibe`:** grief, illness, caring for family, health, money troubles. They're
     private, and in a German application they invite discrimination too. What they show still
     reaches every letter, through the personality.
   - **`vibe` outside its own field:** volunteering, charity, politics and religion read as a
     moral credential, or worse, to a reader outside that field. They can be a `story` for an
     employer whose mission it is (a political story for an organisation against hate online, a
     religious one for a church employer), if the user wants it told there.
   - **`story` needs a link you can name:** a place, a sector, a mission or a craft the story
     shares with a kind of reader. `fits_when` names it: "a Scottish employer; outdoor, hiking or
     tourism". If you can't write a `fits_when`, it's `vibe`.

   A `story` is told only where its `fits_when` matches, and only after the user's yes;
   everywhere else it works like `vibe`. For example: caring for a grandmother until she passed
   is `vibe` (it shows care and that family comes first). Walking the West Highland Way alone is a
   `story` for a Scottish employer or the outdoor trade, and shows grit everywhere else. Years in
   a soup kitchen fit the social sector, food banks or a kitchen, and read as corny anywhere
   else.
6. **Save it** with `save_anecdote` once the user agrees, and show them what you saved.

## Notes on how they work

Not everything worth keeping is a moment. How the user works in a team, what they need to do good
work, what they won't do: save it as an anecdote too, always `vibe`, its title naming the topic
("Wie ich im Team arbeite") and its `story` in their words. It's never told, but what it shows
reaches the personality, and it survives the next rewrite.

## Changing and deleting anecdotes

- `save_anecdote` with an `id` changes only the fields you send. It answers with `before`: saving
  that back undoes the change.
- `delete: true` with the `id` deletes an anecdote for good, when the user asks for it.
- Keep the user's words. When you shorten or sharpen a story, show them the new version first.

## Writing the personality

- **From what the anecdotes show,** notes included. Never from the stories themselves: the
  personality holds no facts. Something the user tells you about themselves along the way goes
  into a note first, so the next rewrite keeps it.
- **4 to 6 sentences, third person,** plain and warm, the way a friend who knows their work would
  put it.
- **No facts at all:** no names, places, employers, job titles, dates, numbers, events or stories.
  A writer reads it next to the CV, and anything factual in it would end up in a letter as if it
  were true and checked.
- **The stranger test** holds for every sentence: no hint at a story, no shorthand.
- **Save the anecdotes first and the personality last,** one after the other: jac marks the
  personality stale when a `shows` line changes after it.
- **Write it whole.** `save_personality` replaces the text: send all of it. Show the user the new
  version first, and save after their yes. It answers with `before`.
- When `dossier_stale` is true, offer to rewrite it.

## Writing the writing style

- **From what the user wrote themselves.** The best source is their own letters in jac: ask which
  ones they wrote or rewrote by hand (`list_applications`, then `get_application`), since a letter
  you or jac wrote and they didn't touch is not their voice. Text they paste into the chat works
  too: a few emails, a post, an old letter. jac doesn't keep it.
- **No text of their own?** When everything recent was written with AI and older texts feel
  foreign, give them a short writing task: 6 to 10 sentences from the middle of a letter, not the
  opening (openings are the hardest part), about a project they liked, typed rather than
  dictated, and unedited. Read it as it comes.
- **Describe how, never what:** sentence length and rhythm, register, the words they reach for and
  the ones they avoid, how they open and close, punctuation habits, how much they say about
  themselves. 3 to 6 sentences, written as instructions another writer can follow ("Short
  sentences. Says 'ich' plainly, no hedging."). No topic, no fact and no phrase lifted from the
  texts, and no habit the texts don't show.
- **From a source in another language** than their letters, describe what carries over (sentence
  length, rhythm, directness, how much they say about themselves), not word choices.
- **One style, not variants.** Whether a letter says Sie, ihr or du is decided per posting. If the
  voice shifts with the register, or with a reader who isn't technical, say so in a sentence.
- **The style rules stay where they are.** What jac can check (no dashes, no "not X but Y") lives
  in the user's style rules; the style is everything else about their voice.
- **Write it whole,** show it, and save it with `save_personality` (`style`) after the user's yes.
  It answers with `before`.

## In a letter

The rules from `get_career` cover it: the personality shapes the motivation and the emphasis,
the style the voice, and an anecdote is told rarely. The first draft tells none unless the user
asked for one; where one clearly fits (its `fits_when` matches, or the posting asks for a story),
suggest it in a line after the draft with the reason, and tell it only after the user's yes.
