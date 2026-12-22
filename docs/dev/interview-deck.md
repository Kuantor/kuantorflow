# Interview questions (#656) — how to use them

Interview questions are cards with a question on the front and **your own best answer** on the back. They exist so the questions you answered badly in a mock interview come back, on the same SM-2 schedule as words, until you answer them well.

**This page is not linked from the site and not in the user guide**, on purpose. Questions are added only by the administrator's console script, so a learner cannot get any. `docs/user-guide.md` describes what a learner can do, and it is also what `/help` and Mykola know. When a learner can add questions themselves, the feature moves into the guide (one `###` heading, plus a line in the privacy section).

## Writing the file

Use either layout. The importer works out which one a file uses by itself.

**The plain layout:** one `## ` heading per question, the answer below it, and an optional `Source:` line.

```markdown
## Why does `set(products)` fail when Product defines `__eq__`?
TypeError: unhashable type. Defining __eq__ sets __hash__ to None.
Fix: def __hash__(self): return hash(self.sku), on what __eq__ compares.
Source: Mock 1, Sigma
```

**The mock-review layout**, the shape of `Mock-N-Weakest.md`:
- `### n.` sections;
- the front of the card is `- **The question:** ...`;
- the back is `- **What a strong answer contains:** ...`;
- the source is the file's `# ` title, up to the ` — `;
- every other bullet is ignored, *What I said* included.

The importer refuses a question with no answer, or one longer than 255 characters, and names its heading. If one question in the file is refused, nothing from that file is added.

**Keep the file outside the repo.** It is personal material, and the repo is public.

## Importing

Run it from the repo root, with the dry run first:

```bash
venv/Scripts/python scripts/import_questions.py --user you@example.com path/to/Mock-1-Weakest.md --dry-run
venv/Scripts/python scripts/import_questions.py --user you@example.com path/to/Mock-1-Weakest.md
```

On PythonAnywhere, upload the file to the home directory and use `venv/bin/python` with `~/Mock-1-Weakest.md`.

- **`--topic "Interview: Osambit"`** picks the topic. The default is *Interview questions*. A new name becomes a **private** topic of yours, and the name of a public topic is refused.
- **Running it again is safe.** A question you already have is skipped, so a corrected file can be re-imported, but only its new questions are added. To change an answer you already have, edit the card on the topic page.

## Reviewing

The **Review** page shows an *Interview questions* link once you have any. The address is `/interview`.

- One question at a time: due ones first, the longest-waiting first, then new ones.
- Answer aloud, then press **Show my answer**, then mark **I had it** or **I didn't**.
- The mark is yours, so it counts as self-marked, like *Fill the gap* (#484):
  - *I had it* sends the question back after a gap that grows up to six days;
  - *I didn't* brings it back tomorrow.
- Only the first mark of the day moves a question.
- When nothing is due, the page says when the next question comes back.

## Who sees them

Only you:
- they live in your private topics;
- a question moves only into another of your private topics;
- a topic that holds a question cannot be made public.

None of these ever deal a question: the games, the word review, the card deck, a topic's printed word list, Mykola.

Gaps, left on purpose:
- a topic's card count includes its questions;
- *My progress* lists a question's schedule beside your words';
- the topic page shows a question in a word card's layout.

The design reasoning is in `design-notes.md`, under *`flashcards.kind`*.
