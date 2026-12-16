"""What the app says when a paid call stops working (#99, #664).

The failure this exists for is **silence**. Every paid path here already
catches its own exception, logs it in full and shows the learner one calm
sentence -- `textgen.generate()`'s "The text could not be written just now",
`topicgen.propose()`'s return of nothing. That is right for almost everything
that goes wrong at Anthropic: a request id and a stack trace are not the
learner's business, and "please try again" is the useful instruction.

**An exhausted credit balance is the exception, because trying again is
exactly the wrong instruction.** It will not work in a minute or an hour, and
nothing else on the page looks broken -- the site keeps serving, the deck is
there, the games play. #99 was filed after that happened: the feature simply
stopped, politely, and said the same thing it says for a network blip.

So this module holds the one question -- *is this the money?* -- and the one
sentence that answers it, with the address to write to. One declaration, in
the repo's usual shape, because the next paid call (`topicgen`, and whatever
follows it) should ask the same question rather than inventing a second answer.

**Detection is by message, not by exception type, and that is deliberate.**
Anthropic reports an exhausted balance as an ordinary `BadRequestError` whose
*text* names the balance; there is no distinct class to catch and no balance
endpoint to poll. ai_agent's `api_error_response()` has read it the same way
since long before this module, and the phrases here are its phrases -- the two
repos are answering one question about one provider, so they agree on purpose.
If Anthropic ever changes the wording, this fails **back to the generic
sentence**, which is the old behaviour rather than a new bug.

There is no proactive check, and the ticket's first line asks for one. A
balance cannot be read without spending a call, so "confirm the credits on
entry" would mean paying for every page load to learn something that only
matters when somebody actually uses a paid feature -- and would still miss the
balance running out one minute later. Catching the failure where it already
happens costs nothing per visit and cannot go stale.
"""

import os

# Overridable so a fork does not write to this address, defaulted so the
# sentence is never half a sentence on a deployment that forgot to set it.
SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "anton.kuznietsov@gmail.com")

CREDIT_PHRASES = ("credit balance", "insufficient credits",
                  "insufficient funds", "billing")

GENERIC_NOTICE = "It could not be done just now. Please try again."


def out_of_credit(error):
    """Whether this failure is the Anthropic balance rather than bad luck.

    Takes the exception itself, so a caller that already holds one does not
    have to stringify it first, and reads it as text for the reason above.
    """
    if not error:
        return False
    text = str(error).casefold()
    return any(phrase in text for phrase in CREDIT_PHRASES)


def credit_notice():
    """The sentence a learner sees when the balance is gone.

    It says what happened, that waiting will not fix it, and who to tell --
    because the person who can fix it is not the person reading the screen.
    """
    return ("This part of the site runs on Claude, and its credit has run "
            f"out. Trying again will not help until it is topped up — please "
            f"email {SUPPORT_EMAIL} and it will be sorted out.")


# #664. The other failure that trying again cannot fix: the key itself is
# refused -- revoked, rotated away, or never valid. Anthropic answers 401 for a
# bad key and 403 for a key without permission, and both say so in the text.
KEY_STATUSES = (401, 403)
KEY_PHRASES = ("authentication_error", "invalid x-api-key", "permission_error")


def key_rejected(error):
    """Whether Anthropic refused the key rather than the request (#664).

    By status code where the exception carries one (the SDK's
    `APIStatusError.status_code`), and by text otherwise, for the reason the
    module docstring gives: no import of `anthropic`, which an install
    without Mykola does not have.
    """
    if not error:
        return False
    if getattr(error, "status_code", None) in KEY_STATUSES:
        return True
    text = str(error).casefold()
    return any(phrase in text for phrase in KEY_PHRASES)


def key_notice():
    """The sentence a learner sees when the key is refused (#664).

    `credit_notice()`'s shape, for its reason: the reader cannot fix it, and
    waiting will not either. It does not say *key* -- that is the admin's word,
    and a learner told about an API key can only wonder whether it is theirs.
    """
    return ("This part of the site runs on Claude, and it cannot reach Claude "
            "just now. Trying again will not help until that is fixed — please "
            f"email {SUPPORT_EMAIL} and it will be sorted out.")


def failure_notice(error, generic=GENERIC_NOTICE):
    """`credit_notice()` when the money is the problem, `key_notice()` when the
    key is (#664), and `generic` otherwise.

    The caller keeps its own wording for everything else: "the text could not
    be written" and "that topic could not be proposed" say which feature failed,
    which one sentence here could not.
    """
    if out_of_credit(error):
        return credit_notice()
    if key_rejected(error):
        return key_notice()
    return generic


# --- #663: the switch that pauses every paid feature ------------------------
#
# A line in `kuantorflow/.env` and a reload, not an admin toggle (Anton's
# decision on #663, 16 Dec 2026): no stored state, no route, nothing for
# `SECRET_KEY` to protect, and nothing to deploy. Removing the key used to be
# the only lever, and it lived in two `.env` files and left Mykola on the page.
#
# Here rather than in `web` because `parsers` asks it too, and `parsers` sits
# below `web` in the import order; this module imports nothing of the app's.

PAUSE_SWITCH = "PAID_PAUSED"
_ON = ("1", "true", "yes", "on")


def paused():
    """Whether the admin has paused every paid feature (#663).

    Read at **request time**, never bound at import -- the rule
    `web._generation_available()` gives, and what lets a test flip it.
    `PAID_PAUSED=0` is how the runbook says to resume, so only the usual
    truthy spellings count.
    """
    return os.environ.get(PAUSE_SWITCH, "").strip().casefold() in _ON


def claude_available():
    """Whether a call to Claude may be made at all: a key, and no pause (#663).

    The one question every paid path asks -- the translator list, the
    glued-translation split, the Quiz's verdict call, and through
    `web._generation_available()` the reader and the topic builder. Mykola
    asks `paused()` instead, because his availability is the agent's import,
    not the key (`chat.MYKOLA_AVAILABLE`). An empty key counts as none.
    """
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()) and not paused()


def paused_notice():
    """The banner on every page while paused, and Mykola's refusal (#663).

    It names what is off rather than saying "everything else works", because
    not everything else does: the Quiz still runs, but without its check of
    answers close in meaning.
    """
    return ("AI features are paused for maintenance: Mykola's chat, Generate a "
            "text, the topic builder and translations in word lookup. In the "
            "Quiz, answers close in meaning are not checked for now. Your "
            "cards, the deck and the other games work as usual.")
