"""
Action logs (issue #30) — a plain-text trail of what the app did, in `logs/`:

    logs/cards.log         what someone did: cards created, skipped, edited,
                           moved and deleted, and the account-level actions
                           beside them — topics appearing, blocks, settings
                           changes, an account removing itself
    logs/dict.log          which translation / dictionary sites were used,
                           and nothing else (#448)
    logs/parsed_files.log  .txt / .docx / .mht notes uploads
    logs/games.log         one line per round of the nine word games (#448)
    logs/gen_texts.log     #237's generated texts, and the refusals of them
    logs/mykola.log        the companion's own events, including the chat
                           ceilings being reached
    logs/requests.log      one line per page served (#555): how long it took,
                           how many database connections it opened, and the
                           account id -- never the email
    logs/model_usage.log   one MODEL-USAGE line per paid model call this
                           repo makes (#562): the feature, the model and the
                           tokens it used; Mykola's own are in mykola.log
    logs/notify.log        one NOTIFY line per email to the admin (#591):
                           the kind, sent / failed / skipped, and why --
                           never the body

Each file is named after what it records, and #448 is what made that true.
`dict.log` had become "anything that went and asked somebody else", so a
reader looking for dictionary lookups found paid model calls and chat
refusals mixed in; and the nine games wrote nothing at all, so "what do
people actually play?" could not be answered from any file.

`cards.log` is the **action** log rather than strictly a card log: it has carried
`USER-BLOCK`, `ACCOUNT-DELETE`, `PREFERRED-NAME` and `TOPIC` lines for a while,
and #161 adds `MOVE` and `SETTINGS`. One file is deliberate — the question these
answer is "what happened to this person's deck, and in what order", and that
reads badly split across three files by category.

Each line is `<timestamp> ACTION key=value …`, so the logs stay greppable
(`grep "word='fount'" logs/*.log`). Values containing spaces are quoted.

**A line written during a request ends with `rid=<id>`** (#555): the request's
id, which `requests.log` and the `X-Request-ID` response header carry too. It
is what ties lines together -- `lookup_started()`'s lines used to be "tied by
the word and the timestamp", which two learners looking up one word in the
same second would merge into one story. `grep rid=3f9a1c02 logs/*.log` is the
whole of one request. A line with no request behind it (a script, the seed)
has no `rid`.

Files rotate every 30 days (Python's timed handler has no calendar-month
unit, so a month is 30 days here) and 12 rotations are kept — a year of
history. The live file keeps its plain name; rotated ones gain a date suffix,
e.g. `cards.log.2026-08-26`.

Logging must never break a user action, so every helper swallows its own
errors: a read-only or full disk costs a log line, not a saved card.

The directory can be redirected with KF_LOGS_DIR (the test suite points it at
a temp directory so it never writes into a real checkout).
"""

import logging
import os
import threading
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

LOGS_DIR = Path(os.environ.get("KF_LOGS_DIR")
                or Path(__file__).parent / "logs")
ROTATE_DAYS = 30
KEEP_ROTATIONS = 12

CARDS = "cards"
DICT = "dict"
PARSED_FILES = "parsed_files"
MYKOLA = "mykola"
GAMES = "games"
GEN_TEXTS = "gen_texts"
REQUESTS = "requests"
MODEL_USAGE = "model_usage"
NOTIFY = "notify"

# The paid model calls this repo makes itself (#562, #612), written out rather
# than built from strings: a typo in a feature name would not fail, it would
# quietly start a fifth row in every usage report.
USAGE_TRANSLATE = "translate"     # parsers._claude_dictionary
USAGE_GENERATE = "generate"       # textgen
USAGE_TOPIC = "topic"             # topicgen, proposing and extending
USAGE_SPLIT = "split"             # parsers._split_glued_translations
USAGE_CHECK = "check"             # answercheck.judge, #612
USAGE_FEATURES = (USAGE_TRANSLATE, USAGE_GENERATE, USAGE_TOPIC, USAGE_SPLIT,
                  USAGE_CHECK)

_configured = {}  # logger name -> the directory it is currently writing to

# Held while a logger is (re)configured (#672). The local server is threaded,
# and a page load sends several requests at once, so after a start or a reload
# several threads reached the `_configured` check together, each saw "not
# configured" and each added a handler -- and every line was written that many
# times for the life of the process. The check is repeated under the lock; the
# one outside it keeps the configured case, every other call, lock-free.
_configure_lock = threading.Lock()


def _logger(name):
    """The rotating logger for one log file, configured on first use."""
    directory = Path(LOGS_DIR)
    logger = logging.getLogger(f"kuantorflow.{name}")
    if _configured.get(name) == str(directory):
        return logger
    with _configure_lock:
        if _configured.get(name) == str(directory):
            return logger
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        directory.mkdir(parents=True, exist_ok=True)
        handler = TimedRotatingFileHandler(
            directory / f"{name}.log", when="midnight", interval=ROTATE_DAYS,
            backupCount=KEEP_ROTATIONS, encoding="utf-8", delay=True,
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False   # these lines belong in the file, not stderr
        _configured[name] = str(directory)
    return logger


# Every character `str.splitlines()` ends a line at (#557). Inside a value it
# would split one event into two lines, the second with no timestamp or
# action, and every reader that counts one event per line would miscount.
# Each is written as its escape instead (`\n`, `\r`, `\x85`, `\u2028`), which
# keeps the line one line and the text greppable.
LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def _value(value):
    text = str(value)
    if text == "" or any(ch.isspace() for ch in text):
        text = "".join(ch.encode("unicode_escape").decode("ascii")
                       if ch in LINE_BREAKS else ch for ch in text)
        return "'" + text.replace("'", "\\'") + "'"
    return text


def request_id():
    """The current request's id (#555), or None outside a request.

    Read from `flask.g`, where `web` puts it before the view runs. Imported
    here rather than at the top: this module is also used by the console
    scripts, which have no request and must not need one.
    """
    try:
        from flask import g, has_request_context
        if has_request_context():
            return g.get("request_id")
    except Exception:       # noqa: BLE001 - an id is never worth an error
        pass
    return None


def _write(name, action, /, **fields):
    """Append one line; never raise — logging is not worth failing a request.

    `name` and `action` are **positional-only** (#558), so a field called
    `action=` or `name=` is an ordinary field. Before, it raised `TypeError`
    while Python bound the arguments, before the `try` below had started --
    the one error this function could not swallow, and it shipped for one
    commit in #448.
    """
    try:
        parts = [action] + [f"{key}={_value(value)}"
                            for key, value in fields.items()
                            if value is not None]
        rid = request_id()
        if rid and "rid" not in fields:
            parts.append(f"rid={rid}")
        _logger(name).info(" ".join(parts))
    except Exception:       # noqa: BLE001 - a broken log must stay harmless
        pass


# --- requests.log -----------------------------------------------------------

def request_served(method, path, endpoint, status, ms, db, user_id,
                   streamed=False, rid=None):
    """One page served (#555). Written by `web`'s request hooks, never by a view.

    **The account id, never the email**: this is a line per page, so it is the
    one log that would otherwise be a complete record of somebody's browsing
    under their address. The id is enough to join it to the other logs when a
    problem needs finding, and it means nothing outside the database.

    `path` is the path alone, without the query string, which can carry a
    looked-up word or a topic name. `db` is how many database connections the
    request opened -- what #554 changes. `streamed` marks a response written
    after the line (the chat and the topic fill): its `ms` and `db` stop where
    the stream starts.
    """
    _write(REQUESTS, "REQUEST", method=method, path=path,
           endpoint=endpoint or "-", status=status, ms=ms, db=db,
           user_id=user_id if user_id is not None else "anonymous",
           streamed="yes" if streamed else None, rid=rid)


def csrf_refused(method, path, endpoint, reason, user_id):
    """A changing request refused for its CSRF token (#647), in requests.log.

    The request that was refused, as `request_served` writes one, and why:
    `missing` (no token sent, or no session to hold one) or `mismatch` (a token
    that is not this session's). A run of them from one account is a page left
    open across a sign-in; from nobody, somebody else's page trying. The account
    id, never the email, for the reason `request_served` gives.
    """
    _write(REQUESTS, "CSRF-REFUSED", method=method, path=path,
           endpoint=endpoint or "-", reason=reason,
           user_id=user_id if user_id is not None else "anonymous")


# --- model_usage.log --------------------------------------------------------

def model_usage(feature, model, message, ms=None):
    """What one paid model call used (#562), read off the API's response.

    The feature's own line (TRANSLATE, GENERATE, TOPIC-PROPOSED, SPLIT) says
    what happened; this says what it **used**, so the day's bill can be added
    up from the logs instead of modelled. Mykola's calls already log the same
    figures through ai_agent (`mykola.usage`, in `mykola.log`); these are the
    four this repo makes itself. Inside a request the line carries `rid=`, so
    it joins the page that caused it in `requests.log`.

    Written beside each call, after the response, and **only when the response
    carries usage** -- a call that raised has nothing to report, and its
    feature line already says it failed. Never raises.
    """
    try:
        usage = getattr(message, "usage", None)
        if usage is None:
            return
        _write(MODEL_USAGE, "MODEL-USAGE", **{
            "feature": feature,
            "model": model,
            "in": getattr(usage, "input_tokens", None),
            "out": getattr(usage, "output_tokens", None),
            "cache_write": getattr(usage, "cache_creation_input_tokens", None) or 0,
            "cache_read": getattr(usage, "cache_read_input_tokens", None) or 0,
            "stop": getattr(message, "stop_reason", None),
            "ms": ms,
        })
    except Exception:       # noqa: BLE001 - a usage line is never worth an error
        pass


# --- notify.log -------------------------------------------------------------

def notify(kind, result, subject, ms=None, error=None, missing=None,
           chars=None, reason=None):
    """One attempt to email the admin (#591), written by `notify` alone.

    `result` is `sent`, `failed`, `skipped` (not configured; `missing` names
    the settings) or `dry-run` (`chars` is the body's length). **Never the
    body**: the notices are about learners, and the log outlives the email.
    The subject is kept -- it says which notice, by account number.
    """
    _write(NOTIFY, "NOTIFY", kind=kind, result=result, subject=subject,
           ms=ms, chars=chars, missing=missing, reason=reason, error=error)


def _user(user):
    """Identify the actor: the signed-in email, or 'anonymous' (issue #30)."""
    return user or "anonymous"


# --- cards.log --------------------------------------------------------------

def _card_fields(entry):
    return {
        "word": entry.get("word"),
        "pos": entry.get("pos"),
        "topic": entry.get("topic"),
    }


def agent_unavailable(error):
    """The `ai_agent` import failed, so Mykola is off (#412).

    **Written because the alternative is silence.** The import is wrapped in a
    bare `except Exception` -- deliberately, since the two repos deploy in
    either order and a missing agent is a supported state, not a crash -- and
    that same catch used to swallow the reason.

    It matters more than the widget: until #412 the agent's `.env` was also how
    `ANTHROPIC_API_KEY` reached this process, so a failed import quietly took
    the word lookup's only configured translator, #237's generated text and
    #406's topic builder with it. Each of those degrades gracefully on its own
    and says nothing, which is three designed silences firing at once from one
    invisible cause.

    In `mykola.log` rather than `cards.log`: this is a fact about the agent, and
    nothing was written to the deck.
    """
    _write(MYKOLA, "AGENT-UNAVAILABLE", error=str(error)[:300])


def word_confirmed(word, source, user=None, first=True):
    """A disputed word was confirmed real by a lexicon (#258).

    Written when the *set* grows, not on every press: a second learner
    disputing a settled word is answered from the table without asking
    anybody, and a line for that would say a question was settled twice.

    In cards.log, which is the action log rather than only a card log -- this
    changes what the deck considers English, and the next round is played with
    it.
    """
    _write(CARDS, "WORD-CONFIRMED", word=word, source=source,
           first="yes" if first else "no", user=_user(user))


def invented_vetted(offered, rejected, words=(), attempts=1):
    """A round's invented words were checked against a lexicon (#389).

    **One line per round, and only when something was rejected** -- a clean
    vet is the normal case and a line for each would bury the interesting one.
    The rejected words are named because they are the evidence: each is a word
    the generator would have marked a learner wrong for knowing.

    `attempts` is how many generate-and-check passes the round needed, which is
    the number to watch. One is the design; a number that creeps up means the
    vet is rejecting so much that the generator is struggling to fill a round.
    """
    _write(GAMES, "INVENTED-VETTED", offered=offered, rejected=rejected,
           words=",".join(sorted(words)) or None, attempts=attempts)


def word_vet_failed(count, error):
    """The lexicon could not be reached while vetting a round (#389).

    Not an error the learner ever sees: the round is played with the words
    unvetted, which is exactly what it did before #389. Worth a line anyway,
    because the failure is otherwise perfectly silent -- and a run of these is
    the difference between "the vet is working" and "the vet has been off for
    a week".
    """
    # In `dict.log` since #448, and deliberately **not** `games.log` beside
    # INVENTED-VETTED: `parsers.wiktionary_pages()` serves #406's topic
    # builder as well as *Real or fake*, so a failed batch is not a game event
    # -- it is a dictionary that did not answer, which is what this log is for.
    _write(DICT, "WORD-VET-FAILED", words=count, error=str(error)[:200])


def topic_proposed(idea, title, words, wanted=0, model=None, user=None):
    """A model proposed a topic and a word list (#406).

    The **idea** is logged because it is the input nobody else records: the
    words are about to become cards and the title becomes a topic row, but the
    sentence that produced them exists only here, and it is the first thing to
    look at when a proposal comes back odd.

    `words` against `wanted` is the number to watch. A model that habitually
    returns fifteen when asked for twenty is a prompt problem, and the approve
    screen hides it -- the learner just sees a slightly short list.
    """
    _write(CARDS, "TOPIC-PROPOSED", idea=idea, topic=title, words=words,
           wanted=wanted, model=model, user=_user(user))


def topic_proposal_failed(idea, error, user=None):
    """The model call behind a proposal failed (#406).

    `textgen`'s rule: the learner is told the topic could not be proposed just
    now, and the cause goes here rather than in front of them. A silent failure
    reads as a bug (#30), and this one is otherwise invisible -- the page simply
    comes back with an empty list.
    """
    _write(CARDS, "TOPIC-PROPOSAL-FAILED", idea=idea,
           error=str(error)[:200], user=_user(user))


def topic_generated(title, asked, saved, skipped=0, failed=0, user=None):
    """A proposed topic was filled in with real cards (#406).

    **One line for the run, beside the per-card CREATE lines rather than
    instead of them.** Every card still logs its own creation through
    `_save_and_log()` -- that is the audit trail and this does not replace it.
    What this adds is the shape of the run: how many were asked for, how many
    became cards, how many were already in the deck (#101) and how many the
    dictionaries could not answer at all.
    """
    _write(CARDS, "TOPIC-GENERATED", topic=title, asked=asked, saved=saved,
           skipped=skipped, failed=failed, user=_user(user))


def topic_extension_proposed(topic, steer, words, wanted=0, model=None,
                             user=None):
    """A model proposed more words for an existing topic (#524).

    `topic_proposed()`'s line for the other half of the machine: the steer is
    the input nobody else records, and `words` against `wanted` shows a prompt
    that habitually comes back short -- here also after the topic's own words
    were dropped from the answer.
    """
    _write(CARDS, "TOPIC-EXTEND-PROPOSED", topic=topic, steer=steer,
           words=words, wanted=wanted, model=model, user=_user(user))


def topic_extended(topic, asked, saved, proposed=0, skipped=0, failed=0,
                   user=None):
    """Approved words were added to an existing topic (#524).

    `topic_generated()`'s shape, plus `proposed`: how many the model offered
    against how many the learner kept is the one number that says whether the
    suggestions are any good.
    """
    _write(CARDS, "TOPIC-EXTENDED", topic=topic, asked=asked,
           proposed=proposed, saved=saved, skipped=skipped, failed=failed,
           user=_user(user))


def progress_viewed(words, topics, since=None, until=None, user=None):
    """A learner opened *My progress* (#493).

    Logged so "does anybody use this?" has an answer, as `EXPORT` is. What it
    showed is not -- the report is the learner's own data, and this log is
    read by the site's admin. `topics` and the dates are the filter, if one
    was applied.
    """
    _write(CARDS, "PROGRESS", words=words,
           topics=", ".join(topics) if topics else None,
           since=since.isoformat() if since else None,
           until=until.isoformat() if until else None, user=_user(user))


def word_list_exported(topic, count, fmt, user=None):
    """A topic's word list was downloaded or opened to print (#496).

    Logged so "does anybody use this?" has an answer. `fmt` is `csv` or
    `print` -- the second is the print page being opened, which is as close to
    "printed" as a server can see.
    """
    _write(CARDS, "EXPORT", topic=topic, cards=count, format=fmt,
           user=_user(user))


def topic_visibility_set(name, public, topic_id=None, user=None,
                         outcome="changed"):
    """A topic was made public or private (#382).

    Its own action rather than a TOPIC line, because this one changes **who can
    read the deck** rather than what is in it -- the question somebody will ask
    the log later is "when did that topic stop being visible, and who did it".

    Refusals are logged too, unlike most reads: `shared` and `taken` are the
    two answers a learner will report as "it did not work", and a line saying
    which is the difference between a bug report and a five-second answer.
    """
    _write(CARDS, "TOPIC-VISIBILITY", topic=name, id=topic_id,
           visibility="public" if public else "private",
           outcome=outcome, user=_user(user))


def topic_created(name, topic_id=None, created_by=None):
    """A new topic row appeared (issue #207).

    Written from utils, where the row is actually created, rather than from the
    route — the same reasoning as set_user_blocked(): there is one place a topic
    can come into existence, and putting the line there is what makes an
    unlogged one impossible.

    `created_by` is the user *id*, not the email the other card lines carry:
    this is called from below the request, where the session is not in reach.
    The CREATE line for the card that caused it follows immediately and names
    the user and the source, so the pair reads as one event.
    """
    # The field is `topic=`, matching the card lines, so one grep finds the
    # topic being created and every card later filed under it. (`name=` would
    # also work since #558, when _write()'s own `name` became positional-only.)
    _write(CARDS, "TOPIC", topic=name, id=topic_id,
           created_by=(created_by if created_by is not None else "anonymous"))


def topic_placed(name, section, position, topic_id=None):
    """An existing topic was moved into a section (issue #203).

    Only the seed script does this, and only to a topic it did not create — a
    name somebody had already started filing cards under, which the curriculum
    then claims. That is the one thing the seed does to other people's data, so
    it does not get to happen without a line saying so.

    `topic=` and `id=`, matching topic_created() and the card lines, so one grep
    still finds a topic's whole history.
    """
    _write(CARDS, "TOPIC-PLACED", topic=name, id=topic_id,
           section=section, position=position)


def topic_claimed(name, section=None, user_id=None):
    """A topic with no creator was given one (issue #394).

    Beside `TOPIC-PLACED` in every way that matters: it is a console script
    changing a row somebody else's work is filed under, with no request behind
    it, so the line goes where the write is. `topic=` and `section=` match the
    lines around it, so one grep still finds a topic's whole history.

    Only a NULL creator is ever claimed, so this line can never mean that a
    topic changed hands.
    """
    _write(CARDS, "TOPIC-CLAIMED", topic=name, section=section,
           created_by=user_id)


def cards_claimed(topic, count, section=None, user_id=None):
    """Cards with no author were given one (issue #396).

    **One line per topic, not per card**, unlike every other card line here.
    Fifty-two CREATE-shaped lines for a single console command would drown the
    day's real card events, and the fact worth keeping is "these cards in this
    topic changed hands from nobody", which one line says. `topic=` keeps it
    greppable beside the card lines it summarises.

    Only a NULL author is ever claimed, so this can never mean that a card was
    taken from somebody.
    """
    _write(CARDS, "CARDS-CLAIMED", topic=topic, count=count, section=section,
           created_by=user_id)


def topic_renamed(old, new, topic_id=None, cards=0):
    """A topic was renamed in bulk by the console script (issue #407).

    Beside `TOPIC-PLACED` and `TOPIC-CLAIMED`: a one-off script changing a row
    that other work is filed under, with no request behind it, so the line goes
    where the write is. `topic=` and `id=` match the lines around it, so one
    grep still finds a topic's whole history -- and the *old* name is here
    because it is the half that stops existing, and the only record that the
    two names were ever one topic.

    `cards=` is how many rows had their `flashcards.topic` string rewritten
    alongside, which is the part of a rename that is easy to leave out (#207).
    """
    _write(CARDS, "TOPIC-RENAMED", topic=new, was=old, id=topic_id,
           cards=cards)


def topics_merged(source, dest, count, source_id=None, dest_id=None,
                  removed=False):
    """Every card in one topic was moved into another (issue #407).

    **One line per topic, not per card**, for `CARDS-CLAIMED`'s reason: a
    hundred MOVE-shaped lines from a single console command would drown the
    day's real card events, and the fact worth keeping is "this topic's cards
    are now in that one", which one line says. `MOVE` stays what it is -- a
    learner moving one card from the topic page (#161).

    `removed=` says whether the emptied source row was deleted, because that is
    the half a re-run depends on: a source still standing is a step that did
    not finish.
    """
    _write(CARDS, "TOPICS-MERGED", topic=dest, was=source, count=count,
           id=dest_id, from_id=source_id, removed=removed)


def card_created(entry, source, user=None, card_id=None, alongside=None):
    """A new card reached the database.

    `alongside` is the id of the card this one deliberately duplicates (#379):
    a learner was shown what they already had, answered "add it anyway", and
    #101 was lifted for that one press. Recorded because a second row for the
    same word and part of speech is otherwise indistinguishable, later, from
    the accident #101 exists to prevent.
    """
    _write(CARDS, "CREATE", **_card_fields(entry), id=card_id,
           langs=_languages(entry), alongside=alongside,
           source=source, user=_user(user))


def card_filled(entry, fields, source, user=None):
    """A duplicate was not written, but it *gained* something (#349).

    Its own action rather than an EDIT or a SKIP. A SKIP says nothing happened
    and this is not that; an EDIT says somebody changed a card and this is not
    that either -- nothing was overwritten, only gaps closed by a fresh lookup.
    `fields` is what actually changed, which is the whole interest of the line
    when asking later which cards still carry a translator outage.
    """
    _write(CARDS, "FILL", **_card_fields(entry), fields=",".join(fields),
           source=source, user=_user(user))


def card_skipped(entry, source, user=None, reason="duplicate"):
    """A card was not written — same word + part of speech already exists
    (issue #101). Worth logging: it explains a card the user expected."""
    _write(CARDS, "SKIP", **_card_fields(entry), reason=reason,
           source=source, user=_user(user))


def card_edited(entry, source, user=None, card_id=None, changed=None):
    """An existing card's content was changed (#176's editor).

    `changed` names the fields, not their values. Which field was touched is what
    answers "when did this card's explanation change?"; storing the old text as
    well would put a copy of the deck in the log, and the card itself is where
    the current value lives.
    """
    _write(CARDS, "EDIT", **_card_fields(entry), id=card_id,
           changed=",".join(changed) if changed else None,
           source=source, user=_user(user))


def card_moved(card_id, word, from_topic, to_topic, user=None):
    """A card changed topic (#177), with **both** ends of the move (#161).

    Its own action rather than an `EDIT changed=topic`, which is what this was
    until #161. Two reasons. A move is the one card change whose *previous* value
    matters — "which topic did this come out of" is the whole question, and an
    EDIT line could only ever name the destination, so `from_topic` was computed
    by the route and thrown away. And `grep MOVE` is how you find them; they were
    otherwise mixed in with every explanation someone retyped.

    `topic=` stays the destination, matching every other card line, so a grep for
    a topic still finds the cards that are in it now. `from=` is the addition,
    and it is absent rather than empty when the card had no topic at all — the
    same way `_write()` drops any None, and "no topic" is a real state (#207).

    The fields are ordered like the other card lines — word, id, then the topics —
    which is why `from` arrives as a `**` dict mid-call: it is a Python keyword
    and cannot be written as `from=`.
    """
    _write(CARDS, "MOVE", word=word, id=card_id, **{"from": from_topic},
           topic=to_topic, source="topic move", user=_user(user))


def settings_changed(requested, stored, user=None):
    """Someone changed their settings (#161).

    Unlogged until now, and the omission cost real diagnosis time: with
    `individual_cards` on (#127) a learner sees none of the shared deck and is
    told a word is "already in the database" that they cannot find (#186). That
    reads as a broken app, and nothing recorded the setting being switched on.

    Both sides are logged because they can differ. `settings_store.update()`
    drops unknown keys and silently replaces invalid values with the default, so
    "I set the translator to Bong" is a real support question whose answer is
    only visible by comparing what arrived with what stuck.

    Values, unlike a card edit's, *are* logged: they are booleans, provider names
    and a number, so there is no deck content and no personal data in them.
    """
    applied = {key: stored[key] for key in sorted(requested) if key in stored}
    # Asked for and not stored at all: a key the store does not know.
    unknown = sorted(key for key in requested if key not in stored)
    # Asked for and stored as something else: the store replaced an invalid value
    # with the default. Recorded as what was *sent*, since the stored value is
    # already in `set=` — without this the log could not answer "I chose Bong and
    # it went back to Google", which is the whole reason both sides are compared.
    rejected = {key: requested[key] for key in sorted(requested)
                if key in stored and requested[key] != stored[key]}
    _write(CARDS, "SETTINGS",
           set=",".join(f"{k}={v}" for k, v in applied.items()) or None,
           rejected=",".join(f"{k}={v}" for k, v in rejected.items()) or None,
           unknown=",".join(unknown) or None,
           user=_user(user))


def card_edit_denied(card_id, topic=None, user=None, reason=None):
    """An edit refused by the ownership rule (#176) — the counterpart to
    DELETE-DENIED, and worth the same line for the same reason."""
    _write(CARDS, "EDIT-DENIED", id=card_id, topic=topic,
           reason=reason, user=_user(user))


def card_deleted(card_id, word, topic=None, user=None, source="topic page"):
    """A card was removed from the database."""
    _write(CARDS, "DELETE", id=card_id, word=word, topic=topic,
           source=source, user=_user(user))


def card_delete_missed(card_id, topic=None, user=None):
    """A delete that hit nothing — the card was already gone."""
    _write(CARDS, "DELETE-MISS", id=card_id, topic=topic, user=_user(user))


def account_deleted(user_id, cards=0, kept=True):
    """An account removed itself, or an admin removed it (#165).

    Recorded without the address, deliberately: the point of the operation is
    to remove the identifier, so writing it into a fresh log line would undo
    part of what the user just asked for. Existing lines are left alone —
    rewriting an append-only audit trail costs more than the identifier is
    worth, and log retention ages them out on its own.
    """
    _write(CARDS, "ACCOUNT-DELETE", id=user_id, cards=cards,
           choice="kept" if kept else "deleted")


def card_add_denied(entry, source, user=None, reason="anonymous"):
    """A save refused because the visitor has no account (#125).

    The counterpart to DELETE-DENIED: it separates "the card never arrived"
    from "the card was refused", which is otherwise guesswork when someone
    reports that a word they added is missing.
    """
    _write(CARDS, "ADD-DENIED", **_card_fields(entry), reason=reason,
           source=source, user=_user(user))


def preferred_name_set(user_id, name, user=None):
    """The learner told Mykola what to call them (ai_agent#62), or asked for
    their real name back (`name` is None). Recorded because it is written by
    the model on the user's behalf: if the wrong thing is stored, the log is
    where you find out what was asked for."""
    # `preferred=`, not `name=`: _write's own first parameter is the log file
    # name, so a field called `name` collides with it.
    _write(CARDS, "PREFERRED-NAME", id=user_id,
           preferred=name if name is not None else "(cleared)",
           user=_user(user))


def user_blocked(user_id, email, reason=None):
    """An account was blocked (#126). Recorded with the address, unlike an
    account deletion: the block is a decision someone may have to justify or
    reverse later, and 'which account?' is the first question asked."""
    _write(CARDS, "USER-BLOCK", id=user_id, email=email, reason=reason)


def user_unblocked(user_id, email):
    """A block was lifted (#126)."""
    _write(CARDS, "USER-UNBLOCK", id=user_id, email=email)


def mykola_denied(user=None):
    """A blocked account's chat request was refused (#126). Worth a line: the
    widget is not rendered for them, so this only happens for a request made
    by hand, or a page loaded before the block took effect."""
    _write(CARDS, "MYKOLA-DENIED", reason="blocked", user=_user(user))


def card_delete_denied(card_id, topic=None, user=None, reason=None):
    """A delete refused by the ownership rule (#162).

    Cheap to record and worth having: it shows whether the rule is getting in
    people's way, and a burst of them is the signature of someone posting
    delete requests by hand.
    """
    _write(CARDS, "DELETE-DENIED", id=card_id, topic=topic,
           reason=reason, user=_user(user))


def _languages(entry):
    """Which translation languages the card carries, for a sense of quality."""
    langs = [lang for lang in ("ukr", "rus") if entry.get(f"translation_{lang}")]
    return "+".join(langs) if langs else "none"


# --- dict.log ---------------------------------------------------------------

def lookup_started(word, translator, explanatory_dictionary, user=None):
    """Who looked up what, and which providers their settings selected. The
    lines below come from the parser, which has no request context — they are
    tied to this one by the word and the timestamp."""
    _write(DICT, "LOOKUP", word=word, translator=translator,
           dictionary=explanatory_dictionary, user=_user(user))


def translations_fetched(word, provider, lang, count, elapsed_ms,
                         fallback_from=None, error=None):
    """One translation site's answer: how many parts of speech came back, how
    long it took, and whether we are here because another provider failed."""
    _write(DICT, "TRANSLATE", word=word, provider=provider, lang=lang,
           pos_count=count, ms=elapsed_ms, fallback_from=fallback_from,
           error=error)


def aspect_pairs(lang, asked, answered, paired, source, error=None):
    """Verb aspect pairs looked up on Wiktionary (#100): how many forms were
    asked, how many answered, how many had a partner, and whether it was the
    script or a card's save that asked. Lexicon traffic, so `dict.log`."""
    _write(DICT, "ASPECT-PAIRS", lang=lang, asked=asked, answered=answered,
           paired=paired, source=source, error=error)


def translation_dropped(word, provider, lang, pos, variant, reason):
    """One translation variant refused for its alphabet (#544): the provider,
    the language and the variant itself, so which translator drifts, and how
    often, can be counted."""
    _write(DICT, "TRANSLATE-DROPPED", word=word, provider=provider, lang=lang,
           pos=pos, variant=variant, reason=reason)


def definitions_fetched(word, provider, count, elapsed_ms,
                        fallback_from=None, error=None):
    """One explanatory dictionary's answer (Oxford / Merriam-Webster /
    Reverso). Merriam-Webster and Reverso are blocked from PythonAnywhere's
    IPs, so these lines are how a silent fallback becomes visible."""
    _write(DICT, "DEFINE", word=word, provider=provider, pos_count=count,
           ms=elapsed_ms, fallback_from=fallback_from, error=error)


def anonymous_limit_hit(kind, used, limit, log=DICT, action=None):
    """A spending ceiling refused somebody (#164, #388, #237, #447, #456).
    `kind` is which pool ran out -- "session", "user", "anonymous", "daily".
    Worth logging: it is the only way to see whether the numbers are sensible.

    **Written to the log of the thing that was refused** (#448). Every refusal
    used to land in `dict.log`, whatever it refused: a chat message, a
    generated text, a recap and a notes upload all sat among the dictionary
    lookups. The caller now says which log -- lookups stay here, generation
    goes to `gen_texts.log`, the chat and the recap to `mykola.log`, the
    upload to `parsed_files.log`.

    `action` names the feature where `kind` alone cannot: #447's account
    ceilings report `kind=user` for both the recap and the upload, and those
    two lines were indistinguishable. The function keeps its name for its
    callers, though half of them are no longer about anonymous visitors.

    **Written as `feature=`**, which says what it is. It once could not be
    `action=`: `_write()`'s own second parameter has that name, and passing it
    raised `TypeError` at the call, before the body that swallows errors had
    started -- shipped for one commit in #448, it broke every refusal it
    touched. Since #558 the parameter is positional-only and `action=` would
    simply be a field, but the lines already say `feature=` and stay so.
    """
    _write(log, "LIMIT", feature=action, kind=kind, used=used, limit=limit)


def chat_message_too_long(chars, limit, user=None):
    """A message to Mykola refused for its length (#564).

    A `LIMIT` line in `mykola.log` beside the chat's other refusals, with
    `kind=length` where theirs name a pool: nothing was spent, and the widget's
    `maxlength` means a learner should never reach this, so a line here is a
    request made by hand or a widget that predates the cap. The message itself
    is not logged, only how long it was.
    """
    _write(MYKOLA, "LIMIT", feature="chat", kind="length", chars=chars,
           limit=limit, user=_user(user))


def paused(feature, user=None):
    """A paid feature refused because the admin paused them all (#663).

    A `PAUSED` line in the log of the thing refused (#448), so a pause shows as
    a pause and not as silence. Only the requests that get past the hidden UI
    reach this -- a page loaded before the pause, or one made by hand -- so
    the lines are few, and each one is a person who tried.
    """
    log = MYKOLA if feature == "chat" else CARDS
    _write(log, "PAUSED", feature=feature, user=_user(user))


def chat_failed(error, stream, user=None):
    """A chat answer that failed at the model, or anywhere after it (#664).

    Before this, an API error in the chat was logged nowhere: the reply was
    mapped to a sentence for the widget, and only the *other* failures reached
    `app.logger`. A revoked key then left no trace but a 200 in
    `requests.log`. The error's text is the admin's, and this is where it
    belongs -- the learner gets `billing`'s sentence instead.
    """
    _write(MYKOLA, "CHAT-FAILED", stream="yes" if stream else "no",
           status=getattr(error, "status_code", None),
           error=f"{type(error).__name__}: {error}", user=_user(user))


def lookup_finished(word, cards, elapsed_ms):
    _write(DICT, "RESULT", word=word, cards=cards, ms=elapsed_ms)


def lookup_degraded(word, cards, dictionary):
    """A lookup that produced cards from the dictionary alone (#349).

    Its own line rather than a flag on RESULT: this is the shape of a
    translator outage, and it is the line you want to count when asking *how
    long was this broken, and how many cards carry the scar*. The individual
    `TRANSLATE` failures above it say which provider refused; this says what
    the learner ended up with.
    """
    _write(DICT, "DEGRADED", word=word, cards=cards, dictionary=dictionary)


def lookup_failed(word, error):
    _write(DICT, "FAILED", word=word, error=error)


# --- parsed_files.log -------------------------------------------------------

def file_parsed(filename, size_bytes, cards, topic=None, user=None,
                elapsed_ms=None):
    _write(PARSED_FILES, "PARSE", file=filename, bytes=size_bytes,
           cards=cards, topic=topic, ms=elapsed_ms, user=_user(user))


def file_rejected(filename, error, user=None):
    """An unsupported extension, or a file the parser could not read."""
    _write(PARSED_FILES, "REJECT", file=filename, error=error, user=_user(user))


def terms_split(lines, terms, model=None, error=None, rejected=None):
    """The AI split of Reverso's glued translation terms (#134) — the flakiest
    step of a file parse, and it fails silently by design. `rejected` counts
    the lines whose reply held a term not in the line (#602), kept whole."""
    _write(PARSED_FILES, "SPLIT", lines=lines, terms=terms, model=model,
           rejected=rejected, error=error)


def text_generated(model=None, supplied=0, used=0, length=None, elapsed_ms=None,
                   error=None, user=None):
    """A text was written from the learner's own words (#237).

    It calls a paid API, so it leaves a line — `terms_split()` above is the
    shape to copy, and for the same reason: a path that costs money and can fail
    quietly is exactly the one that has to say what model it used and what went
    wrong.

    `supplied` and `used` are the honest pair the page shows: how many words
    went into the prompt, and how many of them the text turned out to contain.
    A gap between them is information, not an error — see textgen.generate().

    **In `gen_texts.log` since #448**, having been in `dict.log` on the
    argument that that file answered "what did the app go and ask somebody
    else for". It is named `dict`, and a reader looking for dictionary lookups
    had no reason to expect a paid model call among them.

    **`user=` since #448 too.** This was the only outward-going logger here
    without one, so a hundred GENERATE lines could not be told from a hundred
    anonymous ones -- the first question anybody asks when the bill arrives,
    and #199 has made that question real. `textgen.py` has no request context
    by design, so the actor is handed down by the route, the way
    `lookup_started()` has it handed down for the parser.
    """
    _write(GEN_TEXTS, "GENERATE", model=model, supplied=supplied, used=used,
           words=length, ms=elapsed_ms, error=error, user=_user(user))


def round_played(game, topics, asked, correct=None, stage="graded",
                 direction=None, user=None, close=None):
    """One round of a word game (#448). Nothing wrote one before: `rounds.py`
    held ten activities and a single `applog` call, and that one was about the
    Wiktionary vet rather than the round, so "what do people actually play?"
    could not be answered from any file.

    **One line per round, not per answer.** Per-answer recall belongs to
    #338's table, which is a store to read back from; a log is for counting
    and reading in order, and a line per question would drown the round it
    belongs to.

    `stage` says **when** the line was written, because the games do not all
    have the same moment. Eight grade a submission and log when they do
    (`stage=graded`, with `correct`). *Fill the gap* never submits -- the
    score is the learner's own ticking, held in the page -- so its only server
    event is dealing the round (`stage=dealt`), and `correct` is **absent
    rather than zero**: nobody measured it, and a zero would be a claim. A
    count of rounds is one line per round either way; a count of scores must
    filter on `stage=graded`.

    `topics` is how many were selected, not their names: an eighteen-topic
    selection would make the line unreadable, and which topics exist is
    `cards.log`'s question.
    """
    # `direction` is the Quiz's (#540), absent for every other game: which
    # way round it was asked is the one thing about a quiz round its score
    # cannot say.
    _write(GAMES, "ROUND", game=game, stage=stage, topics=topics,
           asked=asked, correct=correct, close=close, direction=direction,
           user=_user(user))


def answers_checked(lang, asked, result, green=None, yellow=None, red=None,
                    error=None):
    """The Quiz's answers close in meaning, judged by Claude (#612): how many
    were sent, and how they came back -- or that the call failed, in which
    case they stayed wrong by the exact rule. Never the answers themselves."""
    _write(GAMES, "CHECK", lang=lang, asked=asked, result=result, green=green,
           yellow=yellow, red=red, error=error)


class Timer:
    """Elapsed milliseconds for the log lines above: `with Timer() as t: …`.

    The clock stops when the block exits, so `t.ms` still reports the work
    itself when it is read a few statements later.
    """

    def __init__(self):
        self._start = time.monotonic()
        self._end = None

    def __enter__(self):
        self._start = time.monotonic()
        return self

    def __exit__(self, *exc):
        self._end = time.monotonic()
        return False

    @property
    def ms(self):
        end = self._end if self._end is not None else time.monotonic()
        return int((end - self._start) * 1000)


# --- the agent's own logging (ai_agent#71, #75) ---------------------------

# The loggers ai_agent writes to. It is a library, so it emits and does not
# decide where the lines land — that is the application's job, and this is the
# application. Named here rather than imported, so a missing or older ai_agent
# costs nothing.
AGENT_LOGGERS = ("mykola.usage", "mykola.tools")


def attach_agent_logs():
    """Give ai_agent's loggers somewhere to write: logs/mykola.log.

    Without this they inherit the root logger's WARNING and have no handler, so
    every line is discarded — which is how ai_agent#71's token figures and #75's
    tool-choice lines both shipped writing to nothing at all. An observability
    feature that is itself invisible is worse than none, because it is believed.

    Safe to call more than once: `_logger()` reconfigures rather than stacking
    handlers, and the level and propagation are set idempotently.
    """
    handler_owner = _logger(MYKOLA)
    for name in AGENT_LOGGERS:
        logger = logging.getLogger(name)
        logger.handlers = list(handler_owner.handlers)
        logger.setLevel(logging.INFO)
        logger.propagate = False    # the file, not the web server's stderr
