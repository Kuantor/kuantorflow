import inspect
import json
import os
import re
import secrets
import shutil
import sys
import time
import uuid
from pathlib import Path
from datetime import datetime

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    stream_with_context,
    url_for,
)
from jinja2 import ChoiceLoader, Environment, FileSystemLoader
from markupsafe import Markup

import applog
import billing
import games
import notify
import recall
import topicgen
import settings_store
import utils
import parsers
from parsers import lookup_word, parse_notes_preview
from utils import (
    claim_anonymous_message,
    claim_text_generation,
    claim_word_lookup,
    claim_word_lookups,
    existing_words,
    lookups_used_today,
    delete_flashcard,
    delete_user,
    duplicate_topic,
    fill_missing_fields,
    resolve_user_cards,
    flashcard_word_exists,
    get_db_connection,
    get_flashcards_by_topic,
    get_flashcards_by_topics,
    get_topics,
    get_topics_by_section,
    get_user_block,
    find_duplicate,
    find_saved_words,
    confirmed_words,
    private_topics,
    remember_confirmed_word,
    resolve_topic,
    set_topic_visibility,
    move_flashcard,
    set_preferred_name,
    update_flashcard,
    save_flashcard,
    upsert_user,
)

# The Flask object, its configuration, and the identity and permission
# helpers now live in `web.py` (#418). Imported rather than defined, so a
# feature module can take `app` and `is_admin()` from there without
# importing this module and closing a loop.
#
# `import web` is what the routes below actually call through --
# `web.viewer()`, never the copy bound here -- so one patch on
# `web.viewer` reaches this module and every module still to be written
# (#436). The names are bound here as well, and only for that: a handful
# of tests call `app_module.is_admin()` directly rather than patch it,
# and keeping both spellings valid costs nothing.
import web
from web import (
    app,
    _bool_env,
    _admin_emails,
    ADMIN_EMAILS,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_AUTH_AVAILABLE,
    _int_env,
    oauth,
    MAX_MYKOLA_REQUEST_BYTES,
    ANONYMOUS_MESSAGE_LIMIT,
    ANONYMOUS_DAILY_LIMIT,
    LOG_DIR,
    APP_BOOT_ID,
    _current_email,
    DELETE_NOT_YOURS,
    DELETE_SIGN_IN_PROMPT,
    EDIT_NOT_YOURS,
    EDIT_SIGN_IN_PROMPT,
    MOVE_NOT_YOURS,
    MOVE_SIGN_IN_PROMPT,
    ADD_SIGN_IN_PROMPT,
    SIGN_IN_TO_DELETE_ACCOUNT,
    ADMIN_ACCOUNT_UNDELETABLE,
    current_block,
    is_blocked,
    blocked_notice,
    can_add_cards,
    add_refusal,
    can_delete_card,
    _card_refusal,
    can_move_card,
    move_refusal,
    can_edit_card,
    edit_refusal,
    delete_refusal,
    is_admin,
    _current_user_id,
    _identity_token,
    cards_owner_filter,
    viewer,
    current_settings,
    _sections_for_visitor,
    _private_marks,
    GENERATED_COUNT_KEY,
    GENERATION_ANON_LIMIT,
    GENERATION_BUSY_PROMPT,
    GENERATION_DAILY_LIMIT,
    GENERATION_SIGN_IN_PROMPT,
    GENERATION_USER_DAILY,
    GENERATION_USER_LIMIT_PROMPT,
    LOOKED_UP_COUNT_KEY,
    LOOKUP_ANON_DAILY,
    LOOKUP_ANON_LIMIT,
    LOOKUP_BUSY_PROMPT,
    LOOKUP_SIGN_IN_PROMPT,
    LOOKUP_USER_DAILY,
    LOOKUP_USER_LIMIT_PROMPT,
    _generation_available,
    _generation_refusal,
    _lookup_refusal,
)


def _record_sign_in(info):
    """Persist the signed-in identity (#148); return (user_id, preferred_name,
    created), `created` meaning this sign-in made the account (#592).

    Returns (None, None, False) if the row can't be written — an unreachable database
    must not cost the user their login, the same way utils.get_topics() and
    _word_already_saved() already tolerate one.
    """
    google_sub = (info.get("sub") or "").strip()
    email = (info.get("email") or "").strip()
    if not google_sub or not email:
        # sub is mandatory in OIDC, so this means something is badly wrong —
        # sign in anyway, without a row.
        app.logger.warning("Google sign-in without sub/email; not recording it")
        return None, None, False
    try:
        return utils.upsert_user(
            google_sub, email,
            display_name=_claim(info, "name"),
            given_name=_claim(info, "given_name"),
            family_name=_claim(info, "family_name"),
        )
    except Exception:
        app.logger.exception("Could not record the Google sign-in")
        return None, None, False


def _notify_new_account(user_id, info):
    """Email the admin that an account was just made (#592).

    Called only when `upsert_user()` inserted the row, so a returning sign-in
    sends nothing, and never for an admin's own address. The account is named
    by id and `notify.mask_email()`, never the full address. Never raises:
    a failed count or a failed send must not cost the person their sign-in.
    """
    try:
        email = (info.get("email") or "").strip()
        if email.lower() in web.ADMIN_EMAILS:
            return
        try:
            total = utils.count_users()
        except Exception:
            app.logger.exception("Could not count the accounts for #592's notice")
            total = None
        first_name = (_claim(info, "given_name") or _claim(info, "name") or "").split()
        when = datetime.now(recall.LEARNERS_ZONE).strftime("%d %b %Y, %H:%M").lstrip("0")
        lines = ["Somebody signed in to KuantorFlow with Google for the first time.",
                 "",
                 f"Account:  #{user_id}",
                 f"Email:    {notify.mask_email(email)}"]
        if first_name:
            lines.append(f"Name:     {first_name[0]}")
        lines.append(f"When:     {when}, Kyiv time")
        if total is not None:
            lines.append(f"Accounts: {total} in all")
        body = "\n".join(lines) + "\n\n" + notify.BLOCK_HINT
        notify.send_admin_email(notify.KIND_NEW_ACCOUNT,
                                f"KuantorFlow: new account #{user_id}", body)
    except Exception:
        app.logger.exception("The new-account notice failed")


def _claim(info, key):
    """A Google claim as a stored value: blank and missing both become NULL."""
    return (info.get(key) or "").strip() or None


def _email_verified(info):
    """Google's `email_verified` claim as a strict bool (issue #158).

    The claim is a real bool in the ID token but a string in some userinfo
    responses, and `bool("false")` is True — so compare explicitly rather than
    trusting truthiness. Anything unrecognised counts as not verified.
    """
    claim = info.get("email_verified")
    if isinstance(claim, bool):
        return claim
    return str(claim).strip().lower() == "true"


@app.context_processor
def inject_attribution():
    """What a card needs to credit its explanation (#390).

    Three values rather than a rendered string, because the credit is a
    sentence with two links in it and building HTML in Python is how a template
    stops being the place the page is written. `_source_credit.html` is the
    single copy; this is what it reads.
    """
    return {
        "wiktionary_link": parsers.wiktionary_link,
        "wiktionary_licence": parsers.WIKTIONARY_LICENCE,
        "wiktionary_licence_url": parsers.WIKTIONARY_LICENCE_URL,
    }


@app.before_request
def drop_identity_from_before_the_users_table():
    """Sign out a session created before #148, so the next sign-in repairs it.

    Those sessions carry a name, an email and a picture but no `id` key —
    the users row they would point at was never written, and nothing else
    ever fills it in. The visitor still looks signed in, while every card
    they save is attributed to nobody (#89). Session cookies here are
    permanent, so that can go on for 30 days without a visible symptom.

    Dropping the identity costs one sign-in and fixes it for good: the OAuth
    callback writes the users row and puts its id in the session.

    A stored `id` of None is a *different* case — a sign-in whose row could
    not be written — and is deliberately left alone. That one is tolerated by
    design (#148), and signing in again would most likely fail the same way.

    Was registered before the keyword gate so it still ran on a gated
    request; since #199 there is no gate and it is simply the first thing
    that happens on every request.
    """
    user = session.get("user")
    if user is not None and "id" not in user:
        app.logger.info("Dropping a pre-#148 session identity; it has no user id")
        session.pop("user", None)


# --- visits (#598) -----------------------------------------------------------

# The most seconds one check-in may claim: the script sends about once a
# minute, so anything over this is not the script.
MAX_PING_SECONDS = 70

# User agents that are not people. Most robots never run the page's script and
# so never check in at all; these are the ones that do, or that call the route
# by hand. Google's crawler runs scripts but says what it is. One pattern, so
# #600's counter and this route cannot disagree about who is a robot.
ROBOT_AGENTS = re.compile(
    r"bot|crawl|spider|slurp|headless|python-|curl/|wget|facebookexternalhit"
    r"|httpclient|okhttp|go-http|java/|libwww|scrapy|lighthouse|phantomjs"
    r"|yandex|baidu", re.IGNORECASE)


def _is_robot(agent):
    """An empty user agent counts as a robot: every browser sends one."""
    return not (agent or "").strip() or bool(ROBOT_AGENTS.search(agent))


def _visitor_token():
    """This browser's random visitor number (#598), made on first use.

    Kept in the signed session cookie, so a page script cannot choose its own,
    and nothing about it means anything outside the site. An anonymous session
    lasts as long as the browser session, so one browser is one visitor per
    browser session; Reset Auth clears it with the rest.
    """
    token = session.get("visitor")
    if not (isinstance(token, str) and re.fullmatch(r"[0-9a-f]{16}", token)):
        token = secrets.token_hex(8)
        session["visitor"] = token
    return token


def _ping_seconds(raw):
    """The visible seconds a check-in reports, as a whole number in range."""
    try:
        seconds = round(float(raw))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(seconds, MAX_PING_SECONDS))


@app.route("/visit/ping", methods=["POST"])
def visit_ping():
    """One check-in from `static/js/visit.js` (#598): this browser is still
    here, and the page was in front for `active` seconds since the last one.

    **Always 204, and quiet.** A robot is not recorded; a body that is not
    JSON, or comes as `text/plain` from `sendBeacon`, is read anyway; a write
    that fails is logged and the page never hears of it, because nothing the
    learner does depends on this. It claims no quota and writes no
    `requests.log` line (`web._UNLOGGED_ENDPOINTS`): one a minute per open tab
    would bury the pages, and the visit row is the record. A blocked account is
    still counted: a visit is the site's figure, not the learner's writing.
    """
    if _is_robot(request.headers.get("User-Agent")):
        return "", 204
    body = request.get_json(force=True, silent=True)
    body = body if isinstance(body, dict) else {}
    try:
        utils.record_visit(visitor=_visitor_token(), user_id=web._current_user_id(),
                           active=_ping_seconds(body.get("active")),
                           page=bool(body.get("page")))
    except Exception:
        app.logger.exception("Could not record a visit")
    return "", 204


@app.route("/robots.txt")
def robots_txt():
    """Serve `static/robots.txt` at the root, where crawlers look for it (#458).

    **A real file, hand-written and reviewed in a diff**, for the reason
    `seed_words.py` is: generated content cannot be read in a pull request, and
    this is five lines that change once a year. The file is the source of
    truth; `automation/tests/test_robots_txt.py` parses it and checks every
    path it names still matches a route in the URL map, so a renamed route
    cannot quietly fall out of the list.

    A route rather than a static asset, because Flask serves `static/` at
    `/static/...` and no crawler asks for `/static/robots.txt`.

    It shipped **before** #199 and was exempted from the keyword gate, which
    is the only reason shipping it early was worth anything: a crawler will
    never have a keyword. Since #199 there is no gate and no exemption, and
    the file is doing the job it was written for -- a crawler can now reach
    every path it names, which is what makes the Disallow list matter.

    `send_from_directory` rather than reading the file here: it answers
    conditional requests, sets the length and modified time, and a crawler
    re-asking for this file daily is exactly who benefits.
    """
    return send_from_directory(app.static_folder, "robots.txt",
                               mimetype="text/plain")

# The rendered guide, remembered per process and keyed on the file's mtime, so
# an edit shows on the next request rather than the next reload.
_GUIDE_CACHE = {}


def _rendered_guide():
    """`docs/user-guide.md` as HTML, split around a contents list (#460).

    **Rendered at request time, not at build time**, which is the ticket's
    recommendation and the reason is this repo's recurring failure: two copies
    of one truth. A generated HTML file committed beside the guide goes stale
    the day somebody edits the Markdown and forgets the script -- the page
    showing last month while Mykola answers from this month. With nothing
    generated there is nothing to forget.

    `markdown` is imported **here and not at the top of the module**. It is the
    one dependency #460 adds, and a PythonAnywhere deploy that pulls the code
    but misses the `pip install` would otherwise fail at import and take down
    every page on the site rather than this one. Missing, the page offers the
    PDF instead and says so; the rest of the site does not notice.

    The contents list is the eight `##` sections only. Every `###` still gets
    an anchor, so any feature can be linked to -- but thirty-three of them in a
    list above the text would push the guide below the fold on a phone, which
    is what #452 had just finished removing from the topic page.

    The guide is committed content, reviewed in a diff like any other file
    here, which is what makes marking the output safe. It is never anything a
    visitor wrote.
    """
    path = web.USER_GUIDE
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    cached = _GUIDE_CACHE.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        import markdown
    except ImportError:
        app.logger.warning("markdown is not installed; /help offers the PDF")
        return None
    renderer = markdown.Markdown(extensions=["toc", "tables"],
                                 extension_configs={"toc": {"toc_depth": "2-2"}})
    html = renderer.convert(path.read_text(encoding="utf-8"))
    # Title and introduction above the contents, the sections below it.
    split = html.find("<h2")
    if split < 0:
        split = len(html)
    guide = {"head": Markup(html[:split]), "toc": Markup(renderer.toc),
             "body": Markup(html[split:])}
    _GUIDE_CACHE[str(path)] = (mtime, guide)
    return guide


@app.route("/help")
def help_page():
    """The learner's guide as a page (#460). A page rather than a modal, unlike
    *About*: a guide is scrolled, returned to and kept open in a tab."""
    return render_template("help.html", guide=_rendered_guide(),
                           has_pdf=web.USER_GUIDE_PDF.is_file())


@app.route("/help/user-guide.pdf")
def help_pdf():
    """The same guide as a download. Served from `docs/` rather than copied
    into `static/`, because a copy is a second file to keep in step."""
    return send_from_directory(web.USER_GUIDE_PDF.parent,
                               web.USER_GUIDE_PDF.name,
                               mimetype="application/pdf")


@app.route("/login/google")
def login_google():
    """Start the Google OAuth flow (redirects to Google's consent screen)."""
    if not web.GOOGLE_AUTH_AVAILABLE:
        abort(404)
    redirect_uri = url_for("auth_google_callback", _external=True)
    return web.oauth.google.authorize_redirect(redirect_uri)


@app.route("/auth/google/callback")
def auth_google_callback():
    """Google redirects back here. Store the display name/email in the session
    only — nothing is persisted. On any failure, fall back to anonymous."""
    if not web.GOOGLE_AUTH_AVAILABLE:
        abort(404)
    try:
        token = web.oauth.google.authorize_access_token()
    except Exception:  # invalid state, user declined, network error, etc.
        app.logger.exception("Google OAuth callback failed")
        return redirect(url_for("index"))
    info = token.get("userinfo") or {}
    user_id, preferred_name, created = _record_sign_in(info)
    if created:
        _notify_new_account(user_id, info)
    # Persist the signed-in session across browser restarts (30 days, see
    # app.permanent_session_lifetime). Anonymous sessions stay non-permanent.
    session.permanent = True
    session["user"] = {
        # id is None when the row couldn't be written (#148) — every reader
        # must tolerate that, as they already do for anonymous visitors.
        "id": user_id,
        # "there" is a rendering placeholder, never stored as anyone's name.
        "name": _claim(info, "name") or _claim(info, "given_name") or "there",
        "given_name": _claim(info, "given_name"),
        "family_name": _claim(info, "family_name"),
        "preferred_name": preferred_name,
        "email": info.get("email"),
        # Google's own verification of the address, kept so is_admin() (#158)
        # can insist on it. Stored as a strict bool: the claim arrives as a
        # bool from the ID token but as the string "true" from some userinfo
        # responses, and "false" is truthy.
        "email_verified": _email_verified(info),
        "picture": info.get("picture"),
    }
    return redirect(url_for("index"))


@app.route("/logout", methods=["GET", "POST"])
def logout():
    """Sign out: drop the session identity and return to anonymous browsing.

    **A POST** (#647), so it carries the CSRF token like every other change.
    As a GET, any other site could sign a learner out with a link or a
    redirect to it: `SameSite=Lax` keeps the cookie off another site's images
    and forms, but still sends it on a top-level navigation. The GET now
    answers with a page holding a *Sign out* button, so an old bookmark still
    leads somewhere.
    """
    if request.method == "GET":
        return render_template("logout.html")
    session.pop("user", None)
    return redirect(url_for("index"))


@app.route("/auth/reset", methods=["POST"])
def auth_reset():
    """Reset Auth (#98): drop the WHOLE session, returning this browser to
    the state a first-time visitor is in.

    It used to forget two things, the gate pass and the Google identity.
    Since #199 there is no keyword, so what is left is the identity — plus
    the part `/logout` does not do, which is why this is still a separate
    control rather than a second spelling of it: the popup's JavaScript
    clears the app's **browser-side** storage before this POST, and that is
    where Mykola's conversation lives (`localStorage`, keyed on
    `_identity_token()`, #170). Signing out leaves the thread; resetting
    hands the browser back to somebody else.

    Settings files are deliberately untouched: signing back in restores the
    user's preferences.

    Lands on the index now rather than on the gate, because there is no gate
    to land on."""
    session.clear()
    return redirect(url_for("index"))


@app.context_processor
def inject_auth():
    """Expose the signed-in user (if any) and whether Google sign-in is on."""
    return {
        "current_user": session.get("user"),
        "google_auth_enabled": web.GOOGLE_AUTH_AVAILABLE,
        # Admin-only UI is then a plain {% if is_admin %} (#158).
        "is_admin": web.is_admin(),
        # Why the delete-account control is greyed, or None if it isn't (#165).
        "account_delete_refusal": (web.ADMIN_ACCOUNT_UNDELETABLE if web.is_admin()
                                   else None),
        # Callables, not values: they answer per card (#162, #176).
        "can_delete_card": web.can_delete_card,
        "delete_refusal": web.delete_refusal,
        "can_edit_card": web.can_edit_card,
        "edit_refusal": web.edit_refusal,
        "can_move_card": web.can_move_card,
        "move_refusal": web.move_refusal,
        # #125: the sign-in dialog's text, kept in one place so the popup and
        # the JSON refusal cannot drift apart.
        "add_sign_in_prompt": web.ADD_SIGN_IN_PROMPT,
        "can_add_cards": web.can_add_cards(),
        # #126: a blocked visitor is already signed in, so the dialog must not
        # offer them a sign-in link; the Settings popup names the admin.
        "is_blocked": web.is_blocked(),
        "blocked_notice": web.blocked_notice() if web.is_blocked() else None,
        # #663: the admin's switch, read per request, and the sentence the
        # banner and Mykola's refusal share.
        "paid_paused": billing.paused(),
        "paused_notice": billing.paused_notice(),
    }


@app.context_processor
def inject_settings():
    """Expose the active settings to every template (issue #86) — the seam the
    Settings UI (#13), dictionary choice (#20) and language switches (#46)
    will read from."""
    active = web.current_settings()
    return {
        "settings": active,
        # The bounds the Settings popup puts on #235's round-length box, read
        # from the store that validates it rather than written into the markup
        # — the box and sanitize() must agree, and one source is how.
        "gapped_deck_range": settings_store.RANGES["gapped_deck_size"],
        "speech_rate_range": settings_store.RANGES["speech_rate"],
        # The translators this deployment is actually configured for (#353).
        # Read here rather than written into the markup, for the same reason
        # the ranges above are: the panel and the dispatch must agree, and one
        # source is how. Empty is a real state — no key, no translator — and
        # the panel says so rather than showing an empty box.
        "translators": parsers.available_translators(),
        # Every provider, declared. The panel no longer renders these: since
        # #459 it lists only `translators` and `dictionaries`, the ones this
        # deployment can use, because a key is for whoever runs the site and
        # a greyed row only told a learner what the site refuses to do. Kept,
        # not deleted, as the providers themselves are: hidden is not gone.
        "all_translators": parsers.TRANSLATORS,
        # The same pair for the dictionaries (#365). Oxford needs no
        # key, so `dictionaries` is never empty -- which is why the
        # panel has no "none configured" branch on this half.
        "dictionaries": parsers.available_dictionaries(),
        "all_dictionaries": parsers.DICTIONARIES,
        # Who a lookup will really ask, resolved by the same functions the
        # dispatch uses (#384). Not the stored slugs: a choice this deployment
        # cannot serve falls back, deliberately and without touching the
        # setting (#365), so a heading that read the preference would name a
        # provider that is never contacted. Either may be None -- no translator
        # is a real state (#348/#349), and the heading says so by naming only
        # the dictionary.
        "lookup_providers": (
            parsers.resolved_translator(active["translator"]),
            parsers.resolved_dictionary(active["explanatory_dictionary"]),
        ),
    }


def delete_account(user_id, keep_cards=True) -> dict:
    """Delete an account and everything belonging to it (issue #165).

    One implementation, two entry points: the Settings popup calls it for the
    signed-in visitor, and the admin maintenance script calls it with any id.
    Deliberately free of Flask request state so both can.

    The order is the whole design. Files cannot join a database transaction,
    so if something fails midway the account must still be in a state that can
    be retried:

    1. Resolve the cards — the choice the user just made.
    2. Delete the chat transcripts and the settings file.
    3. Delete the users row **last**, once nothing points at it any more.

    Returns what happened, for the confirmation message and the log line.
    """
    result = {"cards": 0, "kept": keep_cards, "logs": False,
              "settings": False, "row": False}

    result["cards"] = utils.resolve_user_cards(user_id, keep_cards)

    log_dir = web.LOG_DIR / str(user_id)
    if log_dir.is_dir():
        shutil.rmtree(log_dir, ignore_errors=True)
        result["logs"] = not log_dir.exists()

    config = settings_store.config_path(user_id)
    try:
        config.unlink()
        result["settings"] = True
    except FileNotFoundError:
        pass  # nothing saved yet — not a failure

    result["row"] = utils.delete_user(user_id)
    return result


@app.route("/account/delete", methods=["POST"])
def account_delete():
    """Delete my account (issue #165), with the card choice the user made.

    Signed-in visitors only: an anonymous visitor has no account, and a
    sign-in whose users row could not be written (#148) has nothing to delete.
    """
    user_id = web._current_user_id()
    if user_id is None:
        return jsonify({"ok": False, "error": web.SIGN_IN_TO_DELETE_ACCOUNT}), 403
    if web.is_admin():
        # Enforced here, not only by greying the button: the control is
        # presentation and a hand-made POST goes straight past it (#162).
        return jsonify({"ok": False, "error": web.ADMIN_ACCOUNT_UNDELETABLE}), 403

    # Anything other than an explicit "delete" keeps the cards. The safer of
    # the two options is the one a malformed request falls back to.
    keep_cards = (request.form.get("cards") or "keep").strip().lower() != "delete"
    try:
        result = delete_account(user_id, keep_cards)
    except Exception:
        app.logger.exception("Account deletion failed for user %s", user_id)
        flash(("Deleting your account failed — nothing was removed. "
               "Please try again.", None))
        return redirect(url_for("index"))

    applog.account_deleted(user_id, cards=result["cards"], kept=result["kept"])
    # The identity only — not the whole session. Deleting an account is not
    # leaving the site, so the visitor stays where they are as an anonymous
    # one; clearing everything, including the browser-side storage, is what
    # Reset Auth is for (#98).
    session.pop("user", None)
    flash((f"Your account was deleted. {result['cards']} card(s) were "
           f"{'kept for other learners' if keep_cards else 'deleted'}.", None))
    return redirect(url_for("index"))


@app.route("/settings", methods=["POST"])
def save_settings():
    """Persist choices from the Settings popup (issues #13/#20) for the
    signed-in user's own config file. Anonymous visitors all share
    config-default.json, so letting one of them write would change the
    settings for every anonymous visitor — the endpoint therefore requires
    a signed-in user (#102); the popup renders read-only for the rest.
    The store drops unknown keys and invalid values, so this endpoint
    cannot corrupt a config file."""
    if not session.get("user"):
        return jsonify({
            "ok": False,
            "error": "Sign in with Google to change settings.",
        }), 403
    changes = request.get_json(silent=True) or {}
    stored = settings_store.update(changes, web._current_user_id(),
                                   web._current_email())
    # Logged here rather than in settings_store (#161): the store is also read
    # on every request and writes a file when one does not exist yet, so logging
    # from inside it would record a *visit* as a change. This is the one place a
    # person deliberately changes something.
    applog.settings_changed(changes, stored, user=web._current_email())
    return jsonify({"ok": True, "settings": stored})


# What a failed database check says out loud (#457). Written for the person
# who pressed the button, which is the whole point: a learner looking at an
# empty deck cannot otherwise tell #127's individual-cards filter or #382's
# private topics -- both of which are working correctly -- from a database
# that is not answering. That use is why this endpoint stays open to everyone
# rather than becoming admin-only.
DB_UNREACHABLE = "The database is not answering. Please try again in a minute."


@app.route("/db/test", methods=["POST"])
def test_db_connection():
    """Is the database reachable? (#184)

    Answers JSON rather than flashing a banner and redirecting, because the
    button moved into the Settings popup, which opens on every page — a
    redirect would drop the visitor onto the index from wherever they were,
    losing a half-typed lookup for the sake of a diagnostic.

    A failure is a normal answer here, not a server error: the caller asked a
    question and gets one, so this stays 200 either way and the popup shows
    what it can.

    **The reason is logged rather than returned** (#457). It used to return
    `str(e)`, and mysql-connector's message names the account and the host:
    `1045 (28000): Access denied for user 'kuantorflow'@'localhost' (using
    password: YES)`. On PythonAnywhere that is the account name and its MySQL
    server, handed to anybody who can POST -- and nothing here checks who is
    asking. Behind the keyword gate that was tolerable; #199 turns "anybody
    who can POST" into the open internet.

    The diagnostic is **moved, not lost**: `app.logger` is where the person
    who can act on it is already looking, and it is the same place the
    spending guards in `web.py` report their own failures.

    Deliberately **not** permission-checked. The honest use above belongs to
    an ordinary learner, and a read-only ping that discloses nothing needs no
    rule about who may ask it -- which is also why the button is not hidden
    for anyone. Settings being read-only for anonymous visitors (#102) is
    about *writing*, and this writes nothing.
    """
    try:
        conn = utils.get_db_connection()
        conn.close()
    except Exception:
        app.logger.exception("The database connection test failed")
        return jsonify({"ok": False, "error": DB_UNREACHABLE})
    return jsonify({"ok": True})


# The games chassis, the ten rounds and the quiz live in `rounds.py` (#418).
# Imported for its **side effects** and nothing else: the routes, the activity
# context processor and `GAME_ROUNDS` all register themselves against the `app`
# object it takes from `web.py`, so there is nothing to bind here and no name to
# read back. Last, so that an import error names the module that failed rather
# than a half-built `app`.
import cards  # noqa: E402,F401
import chat  # noqa: E402,F401
import icons  # noqa: E402,F401
import rounds  # noqa: E402,F401


if __name__ == "__main__":
    # Local development is http://localhost, where a browser accepts no cookie
    # marked Secure — the signed-in identity would never stick (#274). Only this entry
    # point relaxes it, and the deployed WSGI process never runs it. An explicit
    # SESSION_COOKIE_SECURE in .env still wins, for anyone serving locally over
    # HTTPS or reproducing production behaviour.
    if "SESSION_COOKIE_SECURE" not in os.environ:
        app.config["SESSION_COOKIE_SECURE"] = False
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))
