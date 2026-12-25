# kuantorflow

Vocabulary learning for Ukrainian- and Russian-speaking learners of English.

🌐 **Live, and open to everyone: <https://kuantorflow.pythonanywhere.com/>**

KuantorFlow is a **Flask** app. Learners turn dictionary lookups and their own
notes into bilingual flashcards, practise them in ten activities that remember
what each learner knows, and ask **Mykola**, an AI study companion, about any
of it. It runs on PythonAnywhere with MySQL.

📖 **Learning with it?** Read the [user guide](docs/user-guide.md)
([PDF](docs/user-guide.pdf)), also served on the site as **Help**. It is the
single source for what every part of the site does, and Mykola reads it too.

🛠️ **Working on it?** This README is the front door. The reasoning behind each
rule is in [`docs/dev/design-notes.md`](docs/dev/design-notes.md), the deploy
runbook in [`docs/dev/deploy.md`](docs/dev/deploy.md), and the translators and
dictionaries the code supports but this site does not offer are in
[`docs/future-enhancements.md`](docs/future-enhancements.md)
([PDF](docs/future-enhancements.pdf)). [`CLAUDE.md`](CLAUDE.md) is the short
version of the rules.

---

## Features

- **Look a word up** and get a card per part of speech: an English
  explanation and examples from the chosen dictionary (Wiktionary's text is
  copied verbatim and credited), and Ukrainian and Russian translations from
  the chosen translator (Claude by default). Review and edit the card before
  saving, or save automatically.
- **Upload notes** as `.txt`, `.docx` or OneNote `.mht`: simple
  `word - explanation` lines and Reverso copy-pastes become cards.
- **Topics**, grouped into sections. A topic can be **private** to its creator,
  **built from an idea** (Claude proposes the words, the learner approves them,
  the dictionaries fill the cards), extended with more words, and **printed or
  downloaded** as a word list.
- **Ten activities:** Quiz (both directions, accepting either verb aspect and
  answers close in meaning), Multiple choice, Real or fake, Scrambled, Fill the
  gap, Odd one out, Spell it, Rebuild the sentence, Listen and type, and
  Generate a text; plus a flip-card **deck**.
- **Recall:** every graded answer is logged, an SM-2 schedule is derived from
  the log, the games deal due words first, and **Review (N due)** plays them.
- **My progress:** a learner's own report, downloadable as a PDF to send a
  teacher.
- **Mykola**, the chat companion: answers from the guide and the learner's
  cards, saves cards on request, and recaps earlier chats when asked.
- **Accounts** through Google sign-in. Anyone may browse, look up and play;
  saving and editing cards needs an account, and an account edits only its
  own cards (the admin, any card). Settings are per account.
- **Daily ceilings** on every paid action, in three pools (anonymous, per
  account, site-wide), so the open site cannot run up a bill.
- **For the owner:** one log line per request and per paid model call, admin
  emails (new accounts, near-limit warnings, a daily report and visitor count),
  and account blocking.

---

## How it is built

**Three repositories**, checked out side by side:

| Repository | Role |
|---|---|
| **kuantorflow** (this one) | The web app: routes, templates, parsers, settings, database access. |
| **[ai_agent](https://github.com/Kuantor/ai_agent)** | Mykola, the RAG companion. **Imported, never duplicated:** `chat.py` adds it to `sys.path` (`AI_AGENT_PATH`, default `../ai_agent`) and imports `MykolaAgent`. Without it the widget simply does not render. The app injects the functions that touch the database. |
| **[kuantorflow_automation](https://github.com/Kuantor/kuantorflow_automation)** | The test suite, the database backup and the maintenance scripts. Checked out at `../automation/kuantorflow_automation`. |

**Six modules in one dependency direction** (#418):
`web.py` ← `icons.py` ← `cards.py` ← `rounds.py` ← `chat.py` ← `app.py`.
Nothing imports `app.py`. `web.py` holds only what two or more feature modules
need. Beside them sit single-purpose modules: `utils.py` (database access and
the single card write path), `parsers.py` (lookups, uploads, translators and
dictionaries), `games.py` (the one declaration of every activity),
`recall.py`, `progress.py`, `textgen.py`, `topicgen.py`, `answercheck.py`,
`aspects.py`, `promptdata.py`, `applog.py`, `notify.py`, `billing.py` and
`settings_store.py`.

Every paid model call here uses Claude Haiku; Mykola answers on Claude Sonnet 5.5 (ai_agent#99).

---

## Run it locally

```bash
python -m venv venv
venv/Scripts/pip install -r requirements.txt
cp .env.example .env            # then fill it in
venv/Scripts/python scripts/apply_schema.py
venv/Scripts/python app.py      # http://localhost:5000
```

`.env` is gitignored. [`.env.example`](.env.example) documents every key:

- **`SECRET_KEY`** is required; the app refuses to start without it.
- **`DB_*`** for MySQL.
- **`ANTHROPIC_API_KEY`** for the paid features: lookups through Claude, topic
  building, generated texts, answer judging and Mykola. Without it those
  features are not offered at all.
- **`GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`** for sign-in, and
  **`ADMIN_EMAILS`**.
- Optional: the daily ceilings (`*_DAILY`), the admin mailer (`SMTP_*`), and
  the keys of the other translators and dictionaries.

Mykola needs the `ai_agent` repository next to this one.

---

## Tests

Tests live in **kuantorflow_automation**, not here, with their own venv. A
change to the app's behaviour gets a parallel test PR there. From that repo:

```bash
venv/Scripts/python -m pytest -q tests/test_<x>.py              # targeted: the default
venv/Scripts/python -m pytest -q -m "not live"                  # the full offline suite, ~3,500 tests
RUN_DB_ROUNDTRIP=1 venv/Scripts/python -m pytest -q -rs tests/test_<x>_db.py   # real MySQL
```

Every new test is proven to fail by breaking the code it guards, with
`tools/prove_fails.py` (#569). Mykola's own tests are plain scripts in
`ai_agent`.

---

## Deploy (PythonAnywhere)

Read [`docs/dev/deploy.md`](docs/dev/deploy.md) before any deploy that touches
the schema, a script or a key. The standing steps:

1. `git pull` both `kuantorflow` and `ai_agent`.
2. Install requirements into the app's venv when they changed.
3. `venv/bin/python scripts/apply_schema.py --dry-run`, read it, then run it
   without `--dry-run`. It is the only schema step: `schema.sql` describes a
   fresh database, and every change to an existing one is also a step in
   `apply_schema.py`.
4. Reload the web app.

`ANTHROPIC_API_KEY` belongs in `kuantorflow/.env`, and only there (#667):
Mykola runs inside the app and reads the same variable, so rotating the key is
one file and a Reload.

---

## Project structure

```
kuantorflow/
├── app.py, web.py, icons.py, cards.py, rounds.py, chat.py   # the app, in dependency order
├── utils.py, parsers.py, games.py, recall.py, …              # single-purpose modules
├── schema.sql          # a fresh database (CREATE TABLE only)
├── scripts/            # console one-offs: apply_schema.py, seed and claim scripts, reports
├── templates/          # Jinja templates
├── static/             # CSS, JavaScript, images, robots.txt
├── docs/               # the user guide, future enhancements, docs/dev/ for developers
├── reports/            # weekly development reports, and reports/scripts/ (md → PDF/DOCX)
├── logs/               # runtime logs, one file per subject (gitignored)
├── settings/           # per-account settings JSON (gitignored)
└── requirements.txt
```

## License

© 2026 Anton Kuznietsov. All rights reserved. The code is public for reading and review.
