"""The Flask application object and the configuration it is built with.

Split out of `app.py` under #418, and it is the piece that has to exist
first: every feature module the ticket describes needs `app` to decorate
with, and `app.py` cannot hand it over while it is also the module they
are imported *from*. This is the one place the object is created, so a
route module imports it from here and nothing imports `app.py`.

Two things live here. The **boot block** -- the object, its secret and
session lifetime, the environment readers and the values they produce --
and, since step four, the **identity and permission helpers**: who is
asking, whether they are blocked, an admin, or the author of a card, and
what they are told when the answer is no.

They are together because they are the same dependency. A feature module
needs `app` to decorate with and `is_admin()` to ask, and neither may
come from `app.py` without the route table coming too.

Nothing here reads a name that `app.py` defines, which is what keeps the
import one-directional, and every function here is reached through this
module rather than through a copy bound at import -- so one patch on
`web.current_settings` covers every caller in every module, including
the ones #418 has not written yet.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

from flask import Flask, g, jsonify, request, session, url_for
from markupsafe import Markup
from flask.logging import default_handler
from authlib.integrations.flask_client import OAuth
from werkzeug.middleware.proxy_fix import ProxyFix

import applog
import billing
import settings_store
import utils


SECRET_KEY_MISSING = """SECRET_KEY is not set.

The session cookie is signed with it, and the signature is the only thing that
stops a visitor writing their own -- saying they are signed in, that their
address is verified, and that it is the admin's (#445). So this refuses to
start rather than serve with a key somebody could guess.

Put a random one in kuantorflow/.env:

    python -c "import secrets; print(secrets.token_hex(32))"

and add it as  SECRET_KEY=<the value>  (see .env.example).
"""

LOCAL_ENTRY_POINT = "app.py"

RANDOM_KEY_WARNING = """WARNING: SECRET_KEY is not set; using a random key for this run.
         Sessions will not survive a restart. See .env.example."""


def _secret_key():
    """The key the session cookie is signed with, or refuse to start (#445).

    It used to fall back to the literal "dev-secret-change-me", which is in
    this repository. A Flask session cookie is **signed, not encrypted**, so
    that string was the whole of the protection: with it, anyone can mint a
    cookie the app accepts -- measured, past the keyword gate that then
    stood and with `is_admin()` answering True. #199 has since removed the
    gate, which makes this key the *only* thing standing between a visitor
    and an admin session rather than the second of two. #274 hardened this cookie's `Secure`,
    `SameSite` and `HttpOnly` flags, which protect it in transit; none of them
    is relevant to a cookie written from scratch.

    So: **no fixed fallback, ever.** With `SECRET_KEY` set, that is the key.
    Without it, `python app.py` gets a **random** key for that run and a loud
    warning, and every other way of starting refuses.

    Random rather than fixed is the point of the local case. It costs one
    inconvenience -- restarting signs you out, because the old cookies no
    longer verify -- and buys the thing that matters: an unset key can never
    produce a *predictable* one. If this ever misjudges a deployment as local,
    the failure is sessions that do not survive a reload, which is visible and
    harmless, rather than sessions anybody can forge, which is neither.

    The shape is `SESSION_COOKIE_SECURE`'s, a few lines below, and for the
    reason its comment gives: the default is the safe one, so a forgotten
    override breaks locally and visibly rather than quietly unprotecting the
    deployed site.
    """
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    # `python app.py` -- the local entry point, which relaxes the cookie's
    # Secure flag below for the same reason. A WSGI server, a console script
    # and pytest all fail this test, which is intended: only the thing a
    # person runs on their own machine gets the convenience.
    if Path(sys.argv[0]).name == LOCAL_ENTRY_POINT:
        print(RANDOM_KEY_WARNING, file=sys.stderr)
        return secrets.token_hex(32)
    raise RuntimeError(SECRET_KEY_MISSING)


app = Flask(__name__)
# The session cookie is signed with this, and nothing else protects it (#445).
app.secret_key = _secret_key()

# How long a signed-in session survives once marked permanent (see the OAuth
# callback). Keeps the visitor greeted by name across browser restarts without
# any server-side storage — the identity still lives only in the signed cookie.
app.permanent_session_lifetime = timedelta(days=30)


def _bool_env(name, default):
    """A yes/no setting from the environment; unset keeps `default`."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


# The session cookie is this app's entire authentication state: since #40 the
# signed-in Google identity that #158's admin check and #127's ownership filter
# both read, and, until #199 took the keyword gate off, that gate's pass too. Flask leaves every protective flag at its
# default, which means Secure is **off** — so that identity would travel in
# clear text if a request ever arrived over plain HTTP (#274). HttpOnly is
# Flask's default already and is stated here so all three are one decision in
# one place rather than two decisions and an inheritance.
#
# SameSite is **Lax and must not be tightened to Strict**. Authlib keeps the
# OAuth state and nonce in this same session, and Google's callback arrives as a
# top-level GET navigation *from accounts.google.com* — a cross-site request.
# Strict withholds the cookie on exactly that navigation, so the state is gone
# when Authlib checks it, authorize_access_token() raises, and sign-in fails
# with nothing to see but a silent redirect back to the index.
#
# Secure defaults to **on**, which is what the WSGI process on PythonAnywhere
# gets. `python app.py` turns it off at the bottom of this file, because local
# development is http://localhost and a browser accepts no Secure cookie there:
# a sign-in would set the identity, fail to store it, and land back on an
# anonymous page forever. The default is this way round deliberately — a forgotten override
# then breaks locally and visibly, rather than quietly unprotecting the cookie
# on the deployed site, where nothing would look wrong.
app.config.update(
    SESSION_COOKIE_SECURE=_bool_env("SESSION_COOKIE_SECURE", True),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

# PythonAnywhere serves the app behind a proxy; trust its X-Forwarded-*
# headers so absolute URLs (og:image etc.) use https and the real host.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

def _admin_emails(raw=None):
    """The configured administrator addresses, lowercased (issue #158).

    In `.env` rather than a column on `users`, deliberately: the admin's job is
    to block other accounts, so admin-ness must not live in the table that the
    blocking flow edits — nor be reachable by a stray UPDATE or a restored
    backup. It also sidesteps the bootstrap problem, since the first admin has
    no row until they sign in.

    Unset, empty, or all-blank means the site simply has no admin.
    """
    if raw is None:
        raw = os.environ.get("ADMIN_EMAILS", "")
    return frozenset(
        part.strip().lower() for part in raw.split(",") if part.strip()
    )


ADMIN_EMAILS = _admin_emails()

# --- Optional "Sign in with Google" (OAuth 2.0 / OpenID Connect) -------------
# Purely optional: a visitor can sign in to be greeted by name, or stay
# anonymous ("invisible") and use the site exactly as before. Enabled only when
# both credentials are set (see .env.example) — otherwise it disables itself and
# no sign-in button is shown. Since #148 a signed-in identity is recorded in the
# `users` table (email, name, Google's subject id) so that cards, settings and
# chats can belong to someone; anonymous visitors are still never written down.
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET")
GOOGLE_AUTH_AVAILABLE = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)

def _int_env(name, default):
    """A whole-number setting from the environment; anything unparseable falls
    back to the default rather than taking the app down at import time."""
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        app.logger.warning("%s is not a number; using %s", name, default)
        return default


oauth = OAuth(app)
if GOOGLE_AUTH_AVAILABLE:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

# Reject oversized Mykola chat payloads before they reach the model — guards
# against memory blowups and runaway Anthropic API costs. Scoped to the chat
# endpoint rather than a global MAX_CONTENT_LENGTH, so it can't clip legitimate
# (and much larger) .mht uploads on the index route. 1 MB is generous for text.
MAX_MYKOLA_REQUEST_BYTES = 1024 * 1024

# The longest single message to Mykola, in characters (#564). The request cap
# above bounds the question *and* the history together, so on its own it let
# one pasted message of close to a megabyte through -- sent to Mykola's model and counted
# as a single message against ceilings that count messages, not tokens.
# Characters rather than bytes, so a Ukrainian learner gets the same allowance
# as an English one (a Cyrillic letter is two bytes in UTF-8). A tutor's
# questions are a sentence or two; this is for abuse and accidents, and the
# widget's `maxlength` means a learner never meets the refusal. 0 turns it off.
MAX_CHAT_MESSAGE_CHARS = _int_env("MAX_CHAT_MESSAGE_CHARS", 2000)

# How much of Mykola an anonymous visitor gets before signing in (issue #164).
# Every message costs Anthropic credits, and only /mykola/chat can reach the
# model without an account — the recap endpoints return early without one.
#   ANONYMOUS_MESSAGE_LIMIT — per browser session. A nudge, not a spend cap:
#     anonymous sessions are not permanent, so closing the browser or clearing
#     cookies resets it. It is what people actually meet.
#   ANONYMOUS_DAILY_LIMIT — every anonymous message, everyone, per day. This
#     is the one that bounds the bill, counted in the database so it holds
#     across worker processes.
# 0 (or unset) disables either limit. Signed-in users are never limited.
ANONYMOUS_MESSAGE_LIMIT = _int_env("ANONYMOUS_MESSAGE_LIMIT", 10)
# Deliberately **smaller than `CHAT_ALL_DAILY`**, and that gap is the whole
# mechanism (#456): the anonymous ceiling bounds how much of everybody's
# pool anonymous traffic can take, so an account always has the rest. Set
# the two equal and anonymous visitors can empty the shared pool on their
# own, which is the failure this ticket was filed for wearing a new hat.
ANONYMOUS_DAILY_LIMIT = _int_env("ANONYMOUS_DAILY_LIMIT", 15)
# Everybody's chat, per day -- the single number that bounds this app's bill
# (#456). `ai_agent` answers with `claude-sonnet-5-5` (Opus until ai_agent#99)
# where every call this repo makes itself uses Haiku, so one message costs
# roughly ten times one generated text (thirty on Opus, when this was set). At 40 that is a few dollars on the worst day anybody could
# arrange; the old ceilings allowed several hundred a month from one account.
CHAT_ALL_DAILY = _int_env("CHAT_ALL_DAILY", 40)

LOG_DIR = Path(__file__).parent / "mykola_logs"
LOG_DIR.mkdir(exist_ok=True)
APP_BOOT_ID = uuid.uuid4().hex


# --- who is asking, and what they may do ------------------------------------
# The identity and permission helpers (#418, step four). They are here rather
# than in a module of their own because every feature module needs them and
# none of them may import `app.py`: `rounds.py` asking whether a card is this
# visitor's would otherwise pull the whole route table in behind it.
#
# They read `session`, `g`, `ADMIN_EMAILS` and the two data modules, and they
# define nothing that `app.py` defines -- which is what keeps the import
# one-directional, the same property the boot block above has.
#
# **Callers reach them through this module** -- `web.is_admin()`, not a copy
# bound at import. That is #436's rule and it is what makes this move cost no
# test churn: one `monkeypatch.setattr("web.current_settings", ...)` reaches
# `app.py`, `cards_owner_filter()` here, and whatever module is written next.
# The names are still bound into `app.py` as well, for the tests that call
# `app_module.is_admin()` rather than patch it.

def _current_email():
    """Email of the signed-in visitor, or None for anonymous visitors."""
    return (session.get("user") or {}).get("email")


# Refusals shown when a delete is not this visitor's to make (#162). The first
# is the wording given in the issue; the second is #125's problem — no identity
# at all — rather than the card belonging to someone else.
DELETE_NOT_YOURS = ("This card was created by admin or another user. "
                    "You cannot delete the card.")
DELETE_SIGN_IN_PROMPT = ("Sign in with Google to delete cards you have added.")
# #176: the same two refusals, for editing.
EDIT_NOT_YOURS = ("This card was created by admin or another user. "
                  "You cannot edit the card.")
EDIT_SIGN_IN_PROMPT = "Sign in with Google to edit cards you have added."
# #177: moving a card between topics is an edit, with its own wording.
MOVE_NOT_YOURS = ("This card was created by admin or another user. "
                  "You cannot move the card.")
MOVE_SIGN_IN_PROMPT = "Sign in with Google to move cards you have added."
# #125: shown when a visitor with no account tries to write to the database.
# The wording is the issue's own, so the popup says what was specified.
ADD_SIGN_IN_PROMPT = ("Please sign in with Google to make any changes "
                      "of the database.")
# #165: an anonymous visitor has no account, and neither does a sign-in whose
# users row could not be written (#148).
SIGN_IN_TO_DELETE_ACCOUNT = "Sign in with Google to delete your account."
# The admin keeps the site running; removing that account from inside the app
# is a footgun with no upside. Admin-ness lives in ADMIN_EMAILS (#158), so the
# way out is to stop being an admin first — then the account deletes normally.
ADMIN_ACCOUNT_UNDELETABLE = (
    "Admin account cannot be deleted. Remove this address from ADMIN_EMAILS "
    "first, then delete the account.")


def current_block():
    """This visitor's block, or None (issue #126). Cached for the request.

    One query per signed-in request, not per call: the widget, the card pages
    and the save routes all ask, and `g` is exactly the scope the answer is
    valid for. Anonymous visitors have no account to block, so they never
    reach the database here.

    A dead database means no block is visible. That is the same tolerance the
    rest of the app already has (a failed users-row write still signs you in),
    and it fails in the direction that keeps the site usable — a blocked
    account gets its restrictions back the moment the database answers again,
    and #125 still refuses every write while `_current_user_id()` is unusable.
    """
    if "kf_block" not in g:
        try:
            g.kf_block = utils.get_user_block(_current_user_id())
        except Exception:
            app.logger.exception("Could not read the block state")
            g.kf_block = None
    return g.kf_block


def is_blocked():
    """Whether this request's visitor is a blocked account (issue #126)."""
    return current_block() is not None


def blocked_notice():
    """What a blocked user is told when they try to change something (#126).

    Names an admin address so the message is an instruction rather than a
    dead end — that is the whole of the issue's "shown the admin's address so
    they can ask for access back". With no ADMIN_EMAILS configured there is
    nobody to name, so the sentence stops after the fact.
    """
    admin = next(iter(sorted(ADMIN_EMAILS)), None)
    if admin:
        return ("Your account is blocked, so you cannot change the database. "
                f"Write to {admin} to ask for access.")
    return "Your account is blocked, so you cannot change the database."


def can_add_cards():
    """Whether this request's visitor may write cards (issue #125).

    Signed in *and* carrying a users-row id. The id is the requirement rather
    than a name in the session, because #89 records who added a card and a
    card with no owner cannot be deleted by its author later (#162) — so a
    sign-in whose users row could not be written is refused here too. That is
    the fail-closed direction: the alternative writes an unowned card that
    nobody but an admin can ever remove.

    Admin-ness is not consulted: an admin is signed in, so they already pass.

    A blocked account (#126) is refused here too — same answer, different
    reason, which is what `add_refusal()` is for.
    """
    return _current_user_id() is not None and not is_blocked()


def add_refusal():
    """Why this visitor may not add cards, or None if they may.

    Two refusals share one path: no account at all (#125) and an account that
    has been blocked (#126). The distinction only ever shows in the wording,
    so it lives here rather than at each of the four call sites.
    """
    if can_add_cards():
        return None
    return blocked_notice() if is_blocked() else ADD_SIGN_IN_PROMPT


def can_delete_card(card):
    """Whether this request's visitor may delete `card` (issue #162).

    Presentation only — it decides whether the cross is greyed. The rule is
    enforced again in delete_card(), which is what actually protects the row;
    this exists so the UI does not offer an action that will be refused.
    """
    if is_blocked():
        # Checked before admin-ness: an admin who blocked their own account
        # is telling the app something, and #165 already refuses to let the
        # admin delete that account, so this cannot lock the site's owner out
        # of anything permanent.
        return False
    if is_admin():
        return True
    user_id = _current_user_id()
    if user_id is None:
        return False
    return card.get("added_by_user_id") == user_id


def _card_refusal(card, not_yours, sign_in_prompt):
    """Why this visitor may not change `card`, or None if they may.

    The three ways to change a card — delete (#162), edit (#176) and move
    (#177) — share one rule and differ only in wording, so they share this and
    supply their own sentences. A blocked account (#126) is told that instead,
    since it is the more informative answer.
    """
    if can_delete_card(card):
        return None
    if is_blocked():
        return blocked_notice()
    return not_yours if _current_user_id() is not None else sign_in_prompt


def can_move_card(card):
    """Whether this visitor may move `card` to another topic (issue #177).

    A move is an edit: the card sits in a shared topic, but it is still its
    author's, so moving someone else's card is closer to editing theirs than
    to organising your own.
    """
    return can_delete_card(card)


def move_refusal(card):
    """The tooltip explaining why the move control is greyed, or None."""
    return _card_refusal(card, MOVE_NOT_YOURS, MOVE_SIGN_IN_PROMPT)


def can_edit_card(card):
    """Whether this visitor may edit `card` (issue #176).

    Deliberately the same rule as deleting (#162): the admin may change any
    card, a signed-in user only their own, and nobody else at all. Editing a
    card's word is as destructive as removing it — the person who added it
    would find it silently different — so a weaker rule here would undo #162.

    Kept as its own name rather than a call site of can_delete_card so that if
    the two ever do diverge, the change is a visible one.
    """
    return can_delete_card(card)


def edit_refusal(card):
    """The tooltip explaining why the pencil is greyed, or None if it isn't."""
    return _card_refusal(card, EDIT_NOT_YOURS, EDIT_SIGN_IN_PROMPT)


def delete_refusal(card):
    """The tooltip explaining why the cross is greyed, or None if it isn't."""
    return _card_refusal(card, DELETE_NOT_YOURS, DELETE_SIGN_IN_PROMPT)


def is_admin():
    """Whether this request's visitor is an administrator (issue #158).

    Three things must hold, and the check fails closed if any is missing: the
    visitor is signed in, Google reported their email as verified, and the
    address is in ADMIN_EMAILS. Requiring `email_verified` is what stops an
    account that merely *claims* a listed address from inheriting the
    privileges; a session predating this check carries no such claim and is
    therefore not admin until its owner signs in again.

    Nothing uses the privilege yet — #126 (blocking) and #162 (deleting any
    card) are what will ask.
    """
    user = session.get("user") or {}
    if not user.get("email_verified"):
        return False
    email = (user.get("email") or "").strip().lower()
    return bool(email) and email in ADMIN_EMAILS


def _current_user_id():
    """Row id of the signed-in visitor (#89), or None.

    None covers three cases that the database cannot tell apart afterwards and
    does not need to: an anonymous visitor, a sign-in whose users row could not
    be written (#148), and any card saved before the column existed.

    This is the only place the id may come from. It must never be read from
    request data — the review popup posts hidden fields, so a browser could
    otherwise attribute its cards to somebody else.
    """
    return (session.get("user") or {}).get("id")


def _identity_token():
    """Opaque stamp for this identity, or None for an anonymous visitor (#170).

    The chat widget keeps its transcript in localStorage and has to know
    whether a stored thread belongs to whoever is signed in *now* — clearing
    on the way out cannot cover an identity change the browser never sees,
    like a session expiring or being repaired server-side.

    A salted digest rather than the id or the email, because this is written
    into localStorage: readable by anything on the origin and still there
    after sign-out. Equality is the only thing the widget asks of it.

    The token changes if SECRET_KEY does, which discards stored threads once.
    """
    key = _current_user_id() or _current_email()
    if not key:
        return None
    salted = f"{app.secret_key}:{key}".encode("utf-8")
    return hashlib.sha256(salted).hexdigest()[:16]


def cards_owner_filter():
    """The owner to restrict card reads to, or None for the shared deck (#127).

    None whenever the filter cannot mean anything: the setting is off, or the
    visitor has no account to own cards. An anonymous visitor is the case that
    matters — they share config-default.json, so if the toggle were ever left
    on there they would all see an empty site with no way to change it back
    (#102 makes that config read-only for them).

    Returning None rather than a falsy id also keeps the SQL honest: the query
    layer treats None as "no filter", never as "owned by nobody".
    """
    if not current_settings()["individual_cards"]:
        return None
    return _current_user_id()


def viewer():
    """Who is asking, for #382's topic visibility: `(user id, is admin)`.

    Deliberately **not** `cards_owner_filter()`, and passed beside it rather
    than instead of it. That one is #127's setting -- what this visitor asked
    to look at, None when they asked for everything. This is who they *are*,
    which no setting changes, and it is what decides whether a private topic
    exists for them at all.

    Every card read takes both, because the two answer different halves of the
    same query: "whose cards do you want" and "whose topics may you see".

    A dict, spread with `**viewer()`, so the two arrive as **keywords**. Two
    bare positionals after `cards_owner_filter()` read as three anonymous
    filters at twenty-five call sites, and every stub in the test suite would
    have to know their order to stand in for one of these functions.
    """
    return {"viewer_id": _current_user_id(), "admin": is_admin()}


def current_settings():
    """Settings for this request (issue #86): the signed-in user's own config
    file, or the shared default config for anonymous visitors. Always returns a
    complete, valid dict — a missing or corrupt file falls back to defaults."""
    return settings_store.load(_current_user_id(), _current_email())


def _sections_for_visitor(owner=None):
    """`utils.get_topics_by_section()` in the order this visitor asked for (#363).

    The single reader of `alphabetical_topics`, and the reason is the shape of
    the bug it prevents: four pages list topics — the browse tiles, the
    picker, `/topics.json` behind the widget's own re-render, and Mykola's
    context — and a fifth that asked the database directly would quietly be
    the one page ordered differently from the rest. Calling this is how a page
    gets the ordering; there is nothing to remember.

    Raises what the query raises. Callers that must survive a dead database
    already catch it, and `_visible_sections()` is the one that does it for
    the picker.
    """
    if owner is None:
        owner = cards_owner_filter()
    return utils.get_topics_by_section(
        owner, alphabetical=current_settings()["alphabetical_topics"],
        **viewer())


def _private_marks():
    """The padlocks this visitor's browse page draws (#382), or `{}`.

    A map beside the sections rather than a third element in their pairs --
    #223's icons set that precedent, and for the same reason: the pair is read
    by the index page, the move dialog and the Mykola widget's own renderer.

    A dead database costs the padlocks and nothing else, exactly as it costs
    the sections themselves one line above.
    """
    try:
        return utils.private_topics(**viewer())
    except Exception:
        app.logger.exception("Could not list the private topics")
        return {}

# --- what a paid action may spend -------------------------------------------
# The two ceilings (#388's word lookup, #237's generated text) sit beside the
# permission predicates above because they answer the same question in the same
# shape: may this visitor do this, and if not, what are they told. `#388`'s
# `_lookup_refusal()` was written by copying `_generation_refusal()`, and the
# one deliberate difference between them -- whose lookups the `user_id = 0` row
# counts -- is only legible with both in front of you.
#
# They are here rather than with the round or the route that spends, because
# two features spend each of them: the lookup guard covers the index page and
# `/lookup.json`, and the generation guard covers #237's reader and #406's
# topic builder. A guard living in one of its callers would make the other one
# import it from there.

def _generation_available():
    """Whether text generation can run — #237's "no key, no panel" (#253).

    Read at **request time**, never at import. `ANTHROPIC_API_KEY` reaches this
    process only as a side effect of importing `ai_agent`, which loads its own
    `.env` (see AI_AGENT_PATH above), and that import happens after this
    module's constants would have been evaluated. A module-level constant would
    therefore read None on a perfectly working deployment.

    Since #663 it is `billing.claude_available()`: a key **and** no pause, so
    `PAID_PAUSED=1` hides the reader's and the topic builder's panels and
    refuses their routes exactly as a missing key does.
    """
    return billing.claude_available()


# --- #388: what a word lookup may spend -----------------------------------
#
# `parse_word` is the one paid path anybody can reach. One press asks the
# translator **once per language** and then walks the dictionary, and since
# #353 that translator is a licensed API on our own key -- so this is a
# metered spend, not the free scraping #199 was written about. The same
# failure #200 fixed for uploads, and the gate is no answer to it: a shared
# password is not an authorisation, and it does nothing about a signed-in
# learner in a loop.
#
#   LOOKUP_ANON_LIMIT  - per browser session, held in the Flask session with no
#     database behind it. A **nudge, not a spend cap**: clearing cookies resets
#     it, exactly as #164 documents for its own counter. Its job is the sign-in
#     prompt; the daily rows below are what bound the bill.
#   LOOKUP_USER_DAILY  - per account, per day, counted in a row.
#   LOOKUP_ANON_DAILY  - **anonymous lookups only**, per day, counted in the
#     row whose user_id is 0. Deliberately not "everybody": an anonymous run
#     must not be able to exhaust what the people who signed up may spend,
#     which is the failure #199 names for #164's shared ceiling.
#
# Three rather than one because they answer different questions -- "sign in to
# carry on", "you have had a lot today", "the site has had a lot today" -- and
# only the first is something signing in fixes. 0 (or unset) disables any of
# them, which is also how `seed_topics.py` stays unaffected: it never reaches
# this code, since a console script has no session and no request.
LOOKUP_ANON_LIMIT = _int_env("LOOKUP_ANON_LIMIT", 3)
LOOKUP_USER_DAILY = _int_env("LOOKUP_USER_DAILY", 50)
LOOKUP_ANON_DAILY = _int_env("LOOKUP_ANON_DAILY", 150)
# Everybody's lookups, per day (#456). There was no such ceiling: the total
# was "accounts times fifty", and an account costs whatever a Gmail address
# costs. Haiku and two calls per lookup, so this is the cheap pool.
LOOKUP_ALL_DAILY = _int_env("LOOKUP_ALL_DAILY", 250)

# How many words this browser session has looked up, for the anonymous nudge.
LOOKED_UP_COUNT_KEY = "looked_up_words"

LOOKUP_SIGN_IN_PROMPT = (
    "You've looked up your free words. Sign in with Google to look up more "
    "— and to save the cards you make.")
LOOKUP_USER_LIMIT_PROMPT = (
    "You've looked up a lot of words today. Come back tomorrow for more.")
LOOKUP_BUSY_PROMPT = (
    "KuantorFlow has looked up a lot of words today. Please sign in or try "
    "again tomorrow.")
# The whole site's pool (#643): an account's lookups claim the same row, so
# signing in does not get past it -- unlike the anonymous pool above.
LOOKUP_ALL_BUSY_PROMPT = (
    "KuantorFlow has looked up a lot of words today. Please try again "
    "tomorrow.")


def _lookup_refusal():
    """Why this visitor may not look a word up, or None if they may.

    **Called before the providers, never after**, which is the whole point:
    #200's precedent, where notes upload called Claude before the write guard
    and an anonymous visitor could spend the budget on cards that would then be
    refused.

    Returns `{"message": ..., "sign_in": bool}` so the page can offer the
    button that would actually help. Signing in is the way past the anonymous
    nudge and past the anonymous daily ceiling; it is not the way past an
    account's own ceiling, nor the whole site's (#643), and saying otherwise
    would send somebody to a sign-in that changes nothing.

    **Claiming happens here**, which is why this is not a predicate like
    `can_add_cards()`: asking and taking cannot be two steps, or two workers
    both take the last slot.
    """
    if is_blocked():
        return {"message": blocked_notice(), "sign_in": False}

    user_id = _current_user_id()
    if user_id is None:
        used = session.get(LOOKED_UP_COUNT_KEY, 0)
        if LOOKUP_ANON_LIMIT and used >= LOOKUP_ANON_LIMIT:
            applog.anonymous_limit_hit("lookup", used, LOOKUP_ANON_LIMIT,
                                       action="lookup")
            return {"message": LOOKUP_SIGN_IN_PROMPT, "sign_in": True}

    try:
        allowed, scope, used = utils.claim_word_lookup(
            user_id, LOOKUP_USER_DAILY, LOOKUP_ANON_DAILY,
            all_limit=LOOKUP_ALL_DAILY)
    except Exception:
        # Best-effort in the same direction as #164's and #237's counters: an
        # unreachable database cannot enforce a ceiling, and a lookup is still
        # useful when the deck cannot be read -- the review popup is where its
        # cards would go, and it needs no database to draw them.
        app.logger.exception("Could not count the word lookup")
        allowed, scope = True, None

    if not allowed:
        # All three pools, as `chat_refusal()` maps them (#643). Signing in is
        # the way past the anonymous pool only, because an account has one of
        # its own; not past an account's own day, nor past the whole site's.
        answers = {
            "user": (LOOKUP_USER_LIMIT_PROMPT, False, LOOKUP_USER_DAILY),
            "anonymous": (LOOKUP_BUSY_PROMPT, True, LOOKUP_ANON_DAILY),
            "daily": (LOOKUP_ALL_BUSY_PROMPT, False, LOOKUP_ALL_DAILY),
        }
        message, sign_in, limit = answers[scope]
        applog.anonymous_limit_hit(scope, used, limit, action="lookup")
        return {"message": message, "sign_in": sign_in}

    if user_id is None:
        session[LOOKED_UP_COUNT_KEY] = session.get(LOOKED_UP_COUNT_KEY, 0) + 1
    return None


# --- #237: writing a text out of the learner's own words ------------------
#
# The three ceilings, all tunable like #164's pair. They are not really about
# the bill — a 150-word text costs an eighth of a cent — but about a loop (a
# bot, or somebody leaning on the regenerate button) and about the sign-in
# nudge.
#
#   GENERATION_ANON_LIMIT  — per browser session, held in the Flask session
#     with no database behind it. A **nudge, not a spend cap**: clearing
#     cookies resets it, exactly as #164 documents for its own counter. That is
#     fine because the daily ceiling is the thing actually bounding the bill.
#   GENERATION_USER_DAILY  — per account, per day, counted in a row.
#   GENERATION_DAILY_LIMIT — everybody, per day, counted in a row. Anonymous
#     texts count towards it too.
#
# 0 (or unset) disables any of them.
GENERATION_ANON_LIMIT = _int_env("GENERATION_ANON_LIMIT", 1)
GENERATION_USER_DAILY = _int_env("GENERATION_USER_DAILY", 10)
GENERATION_DAILY_LIMIT = _int_env("GENERATION_DAILY_LIMIT", 60)
# Anonymous texts, per day, on their own row (#456). Without it the shared
# ceiling counted everybody, so anonymous traffic exhausting it refused a
# signed-in learner who had spent none of their own ten -- which is the
# failure this ticket was filed for, and the one #388 never had.
GENERATION_ANON_DAILY = _int_env("GENERATION_ANON_DAILY", 20)

# How many texts this browser session has been given, for the anonymous nudge.
GENERATED_COUNT_KEY = "generated_texts"


GENERATION_SIGN_IN_PROMPT = (
    "You've read your free text. Sign in with Google to write more.")
GENERATION_USER_LIMIT_PROMPT = (
    "You've written all your texts for today. Come back tomorrow for more.")
GENERATION_BUSY_PROMPT = (
    "KuantorFlow has written a lot of texts today. Please try again tomorrow.")
# The anonymous pool (#643): since #456 an account has a pool of its own, so
# signing in is the way past this one.
GENERATION_ANON_BUSY_PROMPT = (
    "KuantorFlow has written a lot of texts today. Sign in with Google to "
    "write more, or try again tomorrow.")


def _generation_refusal():
    """Why this visitor may not spend a generation, or None if they may.

    **Called before the API call, never after** — #200 is the precedent and it
    is exactly this shape: notes upload called Claude before the write guard, so
    an anonymous visitor could spend API budget on a card that would then be
    refused. Worse here, because this is the one activity that costs real money
    every time it runs.

    Returns `{"message": …, "sign_in": bool}` so the page can offer the button
    that would actually help. A refusal for being blocked, or by the site-wide
    ceiling, is not something signing in fixes.

    **Claiming happens here**, which is why this is not a predicate like
    `can_add_cards()`: asking and taking cannot be two steps, or two workers
    both take the last slot.
    """
    if is_blocked():
        return {"message": blocked_notice(), "sign_in": False}

    user_id = session.get("user", {}).get("id")
    if user_id is None:
        used = session.get(GENERATED_COUNT_KEY, 0)
        if GENERATION_ANON_LIMIT and used >= GENERATION_ANON_LIMIT:
            applog.anonymous_limit_hit("generate", used, GENERATION_ANON_LIMIT,
                                       log=applog.GEN_TEXTS, action="generate")
            return {"message": GENERATION_SIGN_IN_PROMPT, "sign_in": True}

    try:
        allowed, scope, used = utils.claim_text_generation(
            user_id, GENERATION_USER_DAILY, GENERATION_DAILY_LIMIT,
            anon_limit=GENERATION_ANON_DAILY)
    except Exception:
        # Best-effort in the same direction as #164's counter: an unreachable
        # database cannot enforce a ceiling, and it has already made the deck
        # unreadable, so there are no words to write about anyway.
        app.logger.exception("Could not count the generated text")
        allowed, scope = True, None

    if not allowed:
        # All three pools, as `chat_refusal()` maps them (#643): signing in is
        # the way past the anonymous pool, since #456 gave an account one of
        # its own, and not past an account's own day or the site's.
        answers = {
            "user": (GENERATION_USER_LIMIT_PROMPT, False, GENERATION_USER_DAILY),
            "anonymous": (GENERATION_ANON_BUSY_PROMPT, True, GENERATION_ANON_DAILY),
            "daily": (GENERATION_BUSY_PROMPT, False, GENERATION_DAILY_LIMIT),
        }
        message, sign_in, limit = answers[scope]
        applog.anonymous_limit_hit(scope, used, limit,
                                   log=applog.GEN_TEXTS, action="generate")
        return {"message": message, "sign_in": sign_in}

    session[GENERATED_COUNT_KEY] = session.get(GENERATED_COUNT_KEY, 0) + 1
    return None


# --- what an account may spend in a day (#447) -------------------------------
#
# #164 gave the chat an anonymous allowance and no account one, and #200 made
# the notes upload account-only without a number. Both were right while the
# keyword gate was on: a signed-in visitor was, by construction, somebody who
# had been handed a keyword and then chosen to sign in. #199 removes the gate
# and the premise with it.
#
# And a Google account is a cost barrier rather than a bot barrier -- driving
# the OAuth flow with a real one is ordinary browser automation, and aged
# accounts sell in bulk. So signing in has to *raise* a ceiling rather than
# remove it, which for these three it did.
#
# Sized above a real day's use rather than tightly: a limit a genuine learner
# can reach is worse than none, because it lands on the one person who was
# using the thing properly. 0 turns any of them off.
CHAT_USER_DAILY = _int_env("CHAT_USER_DAILY", 40)
RECAP_USER_DAILY = _int_env("RECAP_USER_DAILY", 5)
RECAP_ALL_DAILY = _int_env("RECAP_ALL_DAILY", 10)
UPLOAD_USER_DAILY = _int_env("UPLOAD_USER_DAILY", 10)
UPLOAD_ALL_DAILY = _int_env("UPLOAD_ALL_DAILY", 40)
# #612: checking Quiz answers that no translation matched, counted per round
# (one Haiku call), so a learner's thirty rounds a day are thirty claims.
CHECK_USER_DAILY = _int_env("CHECK_USER_DAILY", 30)
CHECK_ANON_DAILY = _int_env("CHECK_ANON_DAILY", 30)
CHECK_ALL_DAILY = _int_env("CHECK_ALL_DAILY", 150)

# An account that has spent its own day has nothing to be offered -- signing in
# is what it already did -- so these say "tomorrow" rather than prompting.
# `GENERATION_USER_LIMIT_PROMPT` is the precedent.
CHAT_USER_LIMIT_PROMPT = (
    "You have talked with Mykola a lot today. Come back tomorrow for more.")
RECAP_USER_LIMIT_PROMPT = (
    "You have caught up a lot today. Come back tomorrow for more.")
UPLOAD_USER_LIMIT_PROMPT = (
    "You have imported all your files for today. Come back tomorrow for more.")


def account_refusal(action, all_action, limit, all_limit, prompt):
    """Why this account may not spend another `action` today, or None.

    Two pools since #456: the account's own, then everybody's. The second is
    what bounds the bill -- without it the total is "however many accounts
    somebody cares to create, times the per-account ceiling", and a Google
    account is a cost barrier rather than a bot barrier (#447).

    For the two callers here -- the recap and the notes upload -- there is no
    anonymous pool, because neither is reachable without an account: the recap
    returns early for an anonymous visitor and #200 refuses the upload at the
    door. Chat has all three, and goes through `utils.claim_chat_message()`.

    **Claims as it asks**, like every other guard here, so "may I?" and "then I
    have" cannot drift apart between two workers. A caller that asks must
    therefore be about to spend, which is why each one sits immediately before
    the call it guards and after every cheaper refusal.

    A dead database allows and logs, as #164's counter and #237's both do: an
    unreachable database cannot enforce a ceiling and has already broken the
    page around it.
    """
    user_id = session.get("user", {}).get("id")
    if user_id is None:
        return None
    try:
        allowed, scope, used = utils.claim_pools([
            ("user", action, user_id, limit),
            ("daily", all_action, utils.ALL_ACCOUNTS, all_limit),
        ])
    except Exception:
        app.logger.exception("Could not count %s", action)
        return None
    if allowed:
        return None
    # To the log of the feature refused (#448): the recap is Mykola's, the
    # upload is a parsed file. `action` is what tells the two apart -- both
    # report `kind=user`, and before #448 the lines were identical.
    applog.anonymous_limit_hit(scope, used,
                               limit if scope == "user" else all_limit,
                               log=_ACCOUNT_ACTION_LOGS.get(action, applog.DICT),
                               action=action)
    return prompt

# Which log an account ceiling's refusal belongs in (#448). Keyed on the
# action names `utils.py` writes out, which is the whole point of writing them
# out: a misspelt key here would quietly fall back to `dict.log` rather than
# fail, so the test suite asserts every account action is mapped.
_ACCOUNT_ACTION_LOGS = {
    utils.RECAP: applog.MYKOLA,
    utils.UPLOAD: applog.PARSED_FILES,
}

# What an exhausted chat pool says, and whether signing in would help.
#
# Three different answers, because three different things ran out (#456). An
# anonymous visitor who has used the shared anonymous pool still has somewhere
# to go, so that one offers a sign-in -- #164's shape, and the reason this is
# not one message. An account that has spent its own day has already signed in.
# And when *everybody's* pool is gone, signing in does not help either: an
# account's messages claim the shared row too.
CHAT_ANON_BUSY_PROMPT = (
    "Mykola has answered a lot of questions today. "
    "Sign in with Google to keep chatting, or come back tomorrow.")
CHAT_BUSY_PROMPT = (
    "Mykola has answered a lot of questions today. Please try again tomorrow.")


def chat_refusal():
    """Why this visitor may not send another Mykola message, or None (#456).

    Returns `{"message": ..., "sign_in": bool}` -- `_generation_refusal()`'s
    shape, so the widget can offer a sign-in where one would actually help and
    say "tomorrow" where it would not.

    All three pools in one claim: whoever is asking meets their own ceiling --
    their account's, or the anonymous one -- and then everybody's.

    **This is the expensive path.** `ai_agent` answers with `claude-sonnet-5-5`
    (Opus until ai_agent#99) where every call this repo makes itself uses
    Haiku, so one message costs roughly ten times one generated text. `CHAT_ALL_DAILY` is therefore the
    single number bounding this app's bill, and the reason #456's ceilings are
    as low as they are.

    The **session** nudge is not here: it is a cookie rather than a row, and
    `chat._anonymous_quota_refusal()` checks it first so a refused message
    never reaches the database at all.

    A dead database allows and logs, like every other guard here.
    """
    user_id = session.get("user", {}).get("id")
    try:
        allowed, scope, used = utils.claim_chat_message(
            user_id, CHAT_USER_DAILY, ANONYMOUS_DAILY_LIMIT, CHAT_ALL_DAILY)
    except Exception:
        app.logger.exception("Could not count the chat message")
        return None
    if allowed:
        return None

    answers = {
        "user": (CHAT_USER_LIMIT_PROMPT, False, CHAT_USER_DAILY),
        "anonymous": (CHAT_ANON_BUSY_PROMPT, True, ANONYMOUS_DAILY_LIMIT),
        "daily": (CHAT_BUSY_PROMPT, False, CHAT_ALL_DAILY),
    }
    message, sign_in, limit = answers[scope]
    applog.anonymous_limit_hit(scope, used, limit,
                               log=applog.MYKOLA, action="chat")
    return {"message": message, "sign_in": sign_in}

# --- versioned static URLs (#300) --------------------------------------------
# A browser keys its cache on the URL, so a deploy that rewrites `style.css`
# changes nothing a browser already holds. What that looks like is the reason
# this is here: not a broken page but a **plausible** one -- every rule that
# arrived with the new file missing at once, a button that still looks like a
# button, sections that do not fold. Nobody reports it, because nobody knows
# what it was meant to look like.
#
# Here rather than in a feature module because `icons.py` asks for it and so
# does every template in every other module, and the context processor has to
# be registered once for the whole app -- which is `web.py`'s admission rule
# exactly.

_STATIC_VERSIONS = {}


def _static_version(filename):
    """The version tag for one static file, or None when there is no file.

    The file's **mtime**, in hex to keep the URL short. `git pull` only
    rewrites files it actually changed, so a deploy invalidates precisely what
    it touched -- which is what a content hash would buy, without reading every
    asset. The exception is a fresh clone, which touches everything and costs
    one extra fetch of each asset, once.

    Computed once per process and remembered, including the **None**: a
    PythonAnywhere deploy reloads the web app, so process lifetime is exactly
    the right cache window, and a file that appears while the app is running is
    not seen until a reload -- which is when static assets appear anyway. That
    is `_topic_icon_slugs()`'s argument, and it is the same one.
    """
    if filename not in _STATIC_VERSIONS:
        try:
            mtime = (Path(app.static_folder) / filename).stat().st_mtime
            _STATIC_VERSIONS[filename] = format(int(mtime), "x")
        except OSError:
            _STATIC_VERSIONS[filename] = None
    return _STATIC_VERSIONS[filename]


def static_url(filename, **values):
    """`url_for('static', ...)` with a version the browser can key a cache on.

    **A missing file yields the plain URL rather than raising.** A cache-buster
    must never be the reason a page fails to render: the worst a version-less
    URL does is serve a stale copy, which is the situation this replaces, while
    an exception takes the whole page down.

    `**values` is passed through, so `_external=True` still works -- which
    `_preview_meta.html` needs for the Open Graph image.
    """
    url = url_for("static", filename=filename, **values)
    version = _static_version(filename)
    if not version:
        return url
    return url + ("&" if "?" in url else "?") + "v=" + version


@app.context_processor
def inject_static_url():
    """Templates call `static_url('css/style.css')` instead of `url_for`."""
    return {"static_url": static_url}


# --- the learner's guide (#310, #460) ----------------------------------------
# One file, two surfaces. Mykola indexes it (`chat.MYKOLA_KNOWLEDGE`, #310) and
# the Help page renders it (#460), and this is the only place either of them
# learns where it is. Here rather than in either module because both ask --
# `web.py`'s admission rule exactly -- and because two declarations of "which
# file is the guide" is the drift #310 was written to end: ai_agent kept its own
# description of this app until it answered "why can't I add cards?" from one
# written before #125. A page and a companion reading two different files would
# disagree the same way, each of them confidently.
USER_GUIDE = Path(__file__).parent / "docs" / "user-guide.md"
USER_GUIDE_PDF = USER_GUIDE.with_suffix(".pdf")


# --- streaming ---------------------------------------------------------------
# The Server-Sent Events frame format, here because two features stream: the
# chat and #406's topic fill. Eight lines of protocol rather than anything
# either of them owns, which is the same reason the spending guards are above
# -- a helper with two callers in two features cannot live inside one of them.

def _sse(payload) -> str:
    """One Server-Sent Event carrying a JSON object.

    `ensure_ascii` stays on: the frame travels as one line, and a stray raw
    newline inside a Ukrainian reply would end the event early and split one
    message into two malformed ones.
    """
    return "data: " + json.dumps(payload, ensure_ascii=True) + "\n\n"


# --- the request log (#555) --------------------------------------------------
# The action logs answer "what happened to this person's deck?"; nothing
# answered "how is the site doing?" -- how long pages take for real learners,
# or which lines belong to one request. These hooks give every request an id
# (`g.request_id`, sent back as `X-Request-ID` so a learner can quote it) and
# write one line per request to `requests.log`. applog adds the same id to
# every line written while the request runs, and the server's own error lines
# carry it too (`_RequestIdFilter` below).
#
# Here because the request is everybody's: every feature module's routes pass
# through these hooks, and #418's admission rule puts what two or more of them
# need in this module.
#
# **Logging never breaks a request**, applog's rule, so each hook swallows its
# own failure: a page that cannot be logged is still served.

# Flask's static files are not logged: a page brings its stylesheet, scripts
# and images with it, and a line for each would bury the pages themselves.
# Nor is the visit check-in (#598), one a minute per open tab: its record is
# the `visits` row.
_UNLOGGED_ENDPOINTS = {"static", "visit_ping"}


def _new_request_id():
    return uuid.uuid4().hex[:8]


@app.before_request
def _start_request_log():
    try:
        g.request_id = _new_request_id()
        g.request_started = time.perf_counter()
        g.db_connects = 0
    except Exception:       # noqa: BLE001 - see the section comment
        pass


def _log_request(status, streamed=False):
    """Write this request's line once, whichever hook gets there first."""
    if g.get("request_logged") or request.endpoint in _UNLOGGED_ENDPOINTS:
        return
    g.request_logged = True
    started = g.get("request_started")
    ms = round((time.perf_counter() - started) * 1000, 1) if started else None
    applog.request_served(
        request.method, request.path, request.endpoint, status, ms,
        g.get("db_connects", 0), _current_user_id(), streamed=streamed,
        rid=g.get("request_id"))


@app.after_request
def _finish_request_log(response):
    try:
        if g.get("request_id"):
            response.headers["X-Request-ID"] = g.request_id
        _log_request(response.status_code, streamed=response.is_streamed)
    except Exception:       # noqa: BLE001 - see the section comment
        pass
    return response


@app.teardown_request
def _request_log_fallback(error=None):
    """A request that ended in an exception `after_request` never saw.

    In production Flask turns an unhandled exception into a 500 and still runs
    `after_request`; with exceptions propagated (debug, tests) it does not, and
    the request would leave no line. This writes it as a 500 -- the status the
    visitor got -- unless the line was already written.
    """
    try:
        if error is not None:
            _log_request(500)
    except Exception:       # noqa: BLE001 - see the section comment
        pass


# --- CSRF (#647) --------------------------------------------------------------
# Every request that changes data carries the session's token, or is refused
# here, before any view runs. Until #647 the only defence was the session
# cookie's `SameSite=Lax`: one layer, which depends on the browser and does
# nothing for a GET that changes state. By hand rather than Flask-WTF's
# `CSRFProtect`: it is this one check and two helpers, and the app has no
# other use for WTForms.
#
# The token reaches the server one of two ways: an `X-CSRF-Token` header,
# which `static/js/csrf.js` adds to every `fetch` that changes something, and a
# hidden `csrf_token` field, which `csrf_field()` puts in every POST form. It
# lives in the Flask session (43 characters of a ~4 KB cookie) and is made once
# per session, so a sign-out that clears the session also retires it: a page
# left open across that answers 400 with "reload", which is the right answer.

CSRF_SESSION_KEY = "csrf_token"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
CSRF_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# The only routes that change something without a token, each with its reason.
# A route not named here is checked, so a new one is protected by default.
CSRF_EXEMPT = {
    "visit_ping": "navigator.sendBeacon cannot set a header, and a ping claims "
                  "nothing: it extends the caller's own visit row and no "
                  "other (#598)",
}

CSRF_REFUSED_PAGE = (
    "<!DOCTYPE html><meta charset=\"utf-8\"><title>Please reload</title>"
    "<p>This page is out of date, so the change was not made. "
    "<a href=\"\">Reload the page</a> and try again.</p>")
CSRF_REFUSED_JSON = "This page is out of date. Please reload it and try again."


def csrf_token():
    """This session's token, made on first use."""
    token = session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def csrf_field():
    """The hidden form field, for `{{ csrf_field() }}` inside every POST form."""
    return Markup(f'<input type="hidden" name="{CSRF_FIELD}" value="{csrf_token()}">')


@app.context_processor
def inject_csrf():
    return {"csrf_token": csrf_token, "csrf_field": csrf_field}


def _wants_json():
    """Whether a refusal should answer in JSON: the fetch routes do."""
    path = request.path
    return (request.is_json or path.endswith(".json")
            or path.startswith(("/mykola/", "/api/"))
            or request.accept_mimetypes.best == "application/json")


@app.before_request
def _check_csrf():
    if (request.method not in CSRF_METHODS or request.endpoint is None
            or request.endpoint in CSRF_EXEMPT):
        return None     # nothing changes, no such route (404/405), or exempt
    expected = session.get(CSRF_SESSION_KEY)
    sent = request.headers.get(CSRF_HEADER) or request.form.get(CSRF_FIELD)
    if (isinstance(expected, str) and expected and sent
            and hmac.compare_digest(sent.encode(), expected.encode())):
        return None
    applog.csrf_refused(request.method, request.path, request.endpoint,
                        "mismatch" if expected and sent else "missing",
                        _current_user_id())
    if _wants_json():
        return jsonify({"error": CSRF_REFUSED_JSON}), 400
    return CSRF_REFUSED_PAGE, 400, {"Content-Type": "text/html; charset=utf-8"}


class _RequestIdFilter(logging.Filter):
    """Put the request id on the server's own log lines (`app.logger`).

    Those lines -- `app.logger.exception(...)` all over the feature modules --
    go to the server's error log, and until #555 nothing tied one to the
    request that wrote it. Outside a request the id is `-`.
    """

    def filter(self, record):
        record.request_id = applog.request_id() or "-"
        return True


def _tag_server_log():
    """Prefix Flask's default log format with the request id."""
    try:
        default_handler.addFilter(_RequestIdFilter())
        default_handler.setFormatter(logging.Formatter(
            "[%(asctime)s] rid=%(request_id)s %(levelname)s in %(module)s: "
            "%(message)s"))
    except Exception:       # noqa: BLE001 - see the section comment
        pass


_tag_server_log()
