r"""Add interview question cards from a Markdown file (issue #656).

    venv/Scripts/python scripts/import_questions.py --user you@example.com FILE --dry-run
    venv/Scripts/python scripts/import_questions.py --user you@example.com FILE
    venv/Scripts/python scripts/import_questions.py --user you@example.com FILE --topic "Interview: Sigma"

Each question becomes one card in one of the learner's **private** topics
(default *Interview questions*, made private if it does not exist yet): the
question on the front, the learner's best answer on the back. The cards are
then reviewed at /interview, on the same SM-2 schedule as words.

Two layouts are read:

* **The plain one**, the ticket's: a `## ` heading per question, its answer as
  the body below it, and an optional `Source: ...` line anywhere in the body
  (where the mistake came from -- "Mock 1, Sigma", "Stack Island, island 6").
* **A mock-interview analysis**, the shape the mock reviews are written in:
  `### n.` sections holding `- **The question:** ...` and
  `- **What a strong answer contains:** ...`. The answer is the latter, and
  the source is the file's `# ` title, up to a ` — `. Recognised by the first of those labels,
  so the plain layout never needs a marker.

Shaped like the other one-offs in `scripts/`:

* **`--dry-run` first.** It parses, checks and reports, and writes nothing.
* **Idempotent.** A question this learner already has is skipped, so a
  second run adds nothing (`utils.save_flashcard()`'s rule for questions).
* **All or nothing on a bad file.** A question with no answer, or one longer
  than a card's 255 characters, is named by its heading and nothing is added:
  half a file imported is harder to fix than none.

No model is called and nothing leaves the machine: this is a text parser.
"""

import argparse
import re
import sys

# `scripts/` is what `sys.path` gets when this file is run, not the repo
# root -- so the app's modules below need the root put there first (#442).
import _bootstrap  # noqa: F401

import applog
import utils

DEFAULT_TOPIC = "Interview questions"
# `flashcards.word` is VARCHAR(255), and a question is stored there.
MAX_QUESTION = 255

MOCK_QUESTION = re.compile(r"^\s*-\s*\*\*The question:\*\*\s*(.*)$")
MOCK_ANSWER = re.compile(r"^\s*-\s*\*\*What a strong answer contains:\*\*\s*(.*)$")
SOURCE_LINE = re.compile(r"^\s*Source:\s*(.+?)\s*$", re.IGNORECASE)


def _plain_text(text):
    """Markdown emphasis dropped -- the answer is shown as plain text."""
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text).strip()


def _parse_plain(lines):
    found, heading, body = [], None, []

    def close():
        if heading is None:
            return
        source, answer = None, []
        for line in body:
            match = SOURCE_LINE.match(line)
            if match and source is None:
                source = match.group(1)
            else:
                answer.append(line)
        found.append((heading, heading, _plain_text("\n".join(answer)), source))

    for line in lines:
        if line.startswith("## "):
            close()
            heading, body = line[3:].strip(), []
        elif heading is not None:
            body.append(line)
    close()
    return found


def _parse_mock(lines):
    title = next((line[2:].strip() for line in lines if line.startswith("# ")),
                 None)
    # "Mock 1 (Sigma Software) — the five weakest answers": the part that
    # names the interview is the source; the rest describes the file.
    if title:
        title = title.split(" — ")[0].strip()
    found, heading, question, answer = [], None, None, None

    def close():
        if heading is not None and question is not None:
            found.append((heading, question, answer or "", title))

    for line in lines:
        if line.startswith("### "):
            close()
            heading, question, answer = line[4:].strip(), None, None
            continue
        if heading is None:
            continue
        match = MOCK_QUESTION.match(line)
        if match:
            question = _plain_text(match.group(1))
            continue
        match = MOCK_ANSWER.match(line)
        if match:
            answer = _plain_text(match.group(1))
    close()
    return found


def parse_questions(text):
    """`(cards, errors)` from one file's text.

    `cards` is `[(heading, question, answer), ...]`, the answer ending in a
    `Source: ...` line when the file named one; `errors` names each heading
    that cannot become a card. A pure function, so the tests read it directly.
    """
    lines = text.splitlines()
    mock = any(MOCK_QUESTION.match(line) for line in lines)
    parsed = _parse_mock(lines) if mock else _parse_plain(lines)
    cards, errors = [], []
    for heading, question, answer, source in parsed:
        if not question:
            errors.append(f"'{heading}': no question")
        elif not answer:
            errors.append(f"'{heading}': no answer")
        elif len(question) > MAX_QUESTION:
            errors.append(f"'{heading}': the question is {len(question)} "
                          f"characters, more than {MAX_QUESTION}")
        else:
            if source:
                answer = f"{answer}\n\nSource: {source}"
            cards.append((heading, question, answer))
    return cards, errors


def user_id_for(email):
    """The user id for `--user`, or None when the email matches no account.
    Case-insensitive, like `--user` in `rebuild_schedule.py`."""
    conn = utils.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(%s)",
                       ((email or "").strip(),))
        row = cursor.fetchone()
        cursor.close()
    finally:
        conn.close()
    return row[0] if row else None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Add interview question cards from a Markdown file.",
        epilog="Safe to re-run: a question you already have is skipped.")
    parser.add_argument("file", help="the Markdown file to read")
    parser.add_argument("--user", required=True,
                        help="the account's email; the cards are theirs")
    parser.add_argument("--topic", default=DEFAULT_TOPIC,
                        help=f"a private topic of theirs (default: {DEFAULT_TOPIC!r})")
    parser.add_argument("--dry-run", action="store_true",
                        help="check and report, write nothing")
    args = parser.parse_args(argv)

    with open(args.file, encoding="utf-8") as handle:
        cards, errors = parse_questions(handle.read())
    if errors:
        print("Nothing added. Fix these first:")
        for error in errors:
            print(f"  {error}")
        return 1
    if not cards:
        print("No questions found in the file.")
        return 1

    user_id = user_id_for(args.user)
    if user_id is None:
        print(f"No account with the email {args.user!r}.")
        return 1
    have = {(card["word"] or "").casefold()
            for card in utils.question_cards(user_id)}
    new = [card for card in cards if card[1].casefold() not in have]
    if args.dry_run:
        print(f"Dry run: {len(new)} to add, {len(cards) - len(new)} already "
              f"there, into the private topic {args.topic!r}.")
        for heading, question, _answer in new:
            print(f"  + {heading}: {question[:70]}")
        return 0

    topic_id, outcome = utils.ensure_private_topic(args.topic, user_id)
    if topic_id is None:
        print(f"Nothing added: {args.topic!r} is a public topic, or one that "
              "cannot be made private. Choose another name with --topic.")
        return 1
    added = skipped = 0
    for heading, question, answer in cards:
        entry = {"word": question, "explanation_en": answer, "topic": args.topic}
        card_id = utils.save_flashcard(entry, user_id, kind=utils.CARD_QUESTION)
        if card_id is None:
            skipped += 1
            applog.card_skipped(entry, "interview import", user=args.user)
        else:
            added += 1
            applog.card_created(entry, "interview import", user=args.user,
                                card_id=card_id)
    print(f"Added {added}, already there {skipped}, in {args.topic!r} "
          f"({'new private topic' if outcome == 'created' else 'existing'}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
