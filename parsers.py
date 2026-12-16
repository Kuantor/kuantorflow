"""
Parsers that turn external sources (Reverso Context lookups, OneNote .mht
exports, .txt and .docx notes) into flashcard entry dictionaries ready for
utils.save_flashcard().
"""

import email
import io
import json
import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from typing import NamedTuple
from email import policy
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

import applog
import billing
import promptdata

class LearnerError(ValueError):
    """A failure whose message is written for the learner (#664).

    The home page's lookup and upload show `str()` of this and nothing else.
    Every other exception there becomes one plain sentence and goes to the
    log, because its text was written for a developer -- a provider's status
    code and request id, or a database error naming its host. A `ValueError`
    so that every caller that already catches those keeps working.
    """


REVERSO_URL = "https://context.reverso.net/translation/english-{lang}/{word}"
REVERSO_LANGS = {"ukr": "ukrainian", "rus": "russian"}
DEFINITION_URL = "https://dictionary.reverso.net/english-definition/{word}"
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

# Reverso blocks requests without a browser-like User-Agent.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
}

MAX_TRANSLATIONS = 3
MAX_EXAMPLES = 3
MAX_EXAMPLES_FETCH = 12
MAX_DEFINITIONS = 3

# Reverso tags each translation element with a part-of-speech CSS class.
POS_CLASSES = {"n": "noun", "v": "verb", "adj": "adjective", "adv": "adverb"}


# Punctuation a space must not precede, and brackets a space must not follow
# (#359). The ellipsis is deliberately absent: `...` is Oxford's omission
# marker rather than the end of a sentence, and "It's about time you ..." is
# how Oxford writes it.
_SPACE_BEFORE_PUNCTUATION = re.compile(r"\s+([,.;:!?)\]])")
_SPACE_AFTER_BRACKET = re.compile(r"([(\[])\s+")


def _readable(text):
    """One scraped string, tidied of the separator's own footprints (#359).

    Every extraction below reads a node as `get_text(" ", strip=True)`, and
    the separator is load-bearing - without it Oxford's markup glues words
    together, `...help with literacy and <span>numeracy</span>.` coming out as
    `literacy andnumeracy.`. The cost is a space wherever an element ends and
    punctuation follows, which is exactly what happens when a sentence ends on
    the word being looked up:

        Are your grandparents still alive ?

    So it is not sporadic, it is systematic: a lookup's own examples are the
    ones most likely to end on the headword, and all three for `alive` did.
    Same footprint around a parenthetical of its own - `( = spread quickly )`.
    """
    collapsed = " ".join(text.split())
    tidied = _SPACE_BEFORE_PUNCTUATION.sub(r"\1", collapsed)
    return _SPACE_AFTER_BRACKET.sub(r"\1", tidied)


def _node_text(el):
    """The readable text of one element - the single seam where scraped
    markup becomes something a learner reads, so the tidy-up happens once
    rather than in whichever caller last noticed it was needed."""
    return _readable(el.get_text(" ", strip=True))


def _fetch_reverso(word, lang):
    """
    Fetch one english-<lang> Reverso Context page.
    Returns (pos_translations, examples) where pos_translations maps a part
    of speech ('noun', 'verb', 'adjective', 'adverb', or 'other') to its top
    translations, and examples is a list of (english, target) sentence pairs.
    """
    url = REVERSO_URL.format(lang=lang, word=quote(word))
    resp = requests.get(url, headers=HEADERS, timeout=10)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")

    elements = soup.select("#translations-content .translation")
    if not elements:
        elements = soup.select("a.translation")

    pos_translations = {}
    for el in elements:
        term_el = el.select_one(".display-term")
        term = (term_el or el).get_text(strip=True)
        if not term:
            continue
        classes = set(el.get("class") or [])
        pos = next(
            (name for cls, name in POS_CLASSES.items() if cls in classes),
            "other",
        )
        terms = pos_translations.setdefault(pos, [])
        if term not in terms and len(terms) < MAX_TRANSLATIONS:
            terms.append(term)

    examples = []
    for example in soup.select("div.example")[:MAX_EXAMPLES_FETCH]:
        src = example.select_one(".src .text")
        trg = example.select_one(".trg .text")
        if src and trg:
            examples.append((
                _node_text(src),
                _node_text(trg),
            ))

    return pos_translations, examples


def _match_examples(terms, examples):
    """
    Pick example pairs whose target sentence contains one of the given
    translations, so each part-of-speech card gets examples of that usage.
    Returns (examples_en, examples_target), at most MAX_EXAMPLES each.
    """
    patterns = [
        re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE) for term in terms
    ]
    matched = [
        (en, target)
        for en, target in examples
        if any(pattern.search(target) for pattern in patterns)
    ][:MAX_EXAMPLES]
    return [en for en, _ in matched], [target for _, target in matched]


def _fetch_definitions(word):
    """
    Fetch short English definitions from Reverso's dictionary
    (dictionary.reverso.net), grouped by part of speech.
    Returns e.g. {'verb': ['simplify a process...'], 'noun': [...]}.
    Definitions marked 'very common' on the page are preferred.
    """
    url = DEFINITION_URL.format(word=quote(word))
    resp = requests.get(url, headers=HEADERS, timeout=10)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")

    # POS labels and definition entries are siblings, so walk the page in
    # document order and remember which POS section we are in.
    collected = {}  # pos -> list of (is_common, text)
    current_pos = None
    for el in soup.select(".definition-pos-block__pos, .definition-example__def"):
        classes = el.get("class", [])
        if "definition-pos-block__pos" in classes:
            current_pos = el.get_text(strip=True).lower()
            continue
        if current_pos is None:
            continue
        # The clean sense text lives in the mention-sentence child; the
        # element also contains category/domain chips we don't want.
        sentence = el.select_one(".definition-example__mention-sentence")
        text = _node_text(sentence or el)
        if text:
            is_common = any("very-common" in cls for cls in classes)
            collected.setdefault(current_pos, []).append((is_common, text))

    definitions = {}
    for pos, entries in collected.items():
        ordered = [t for c, t in entries if c] + [t for c, t in entries if not c]
        defs = []
        for text in ordered:
            if text not in defs:
                defs.append(text)
            if len(defs) >= MAX_DEFINITIONS:
                break
        definitions[pos] = defs
    return definitions


def _google_translate(text, source, target):
    """
    Translate text with Google Translate's public JSON endpoint
    (no API key; fine for light personal use). Language codes are
    Google's own, e.g. 'ru', 'uk'.
    """
    params = {"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text}
    resp = requests.get(GOOGLE_TRANSLATE_URL, params=params,
                        headers=HEADERS, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    return "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()


# Card-field suffix -> ISO 639-1 code. Google and Bing use the same codes.
GOOGLE_LANGS = {"ukr": "uk", "rus": "ru"}


# --- the alphabet check (#544) ------------------------------------------------
# A translation can come back in the wrong alphabet or the wrong language, and
# nothing used to check: 语言学 in a Ukrainian field, языкознавство offered as
# Ukrainian, and -- the invisible one -- екзубeрантний with one Latin "e". That
# last one looks identical to the right word and is not equal to it, so a
# learner who types it correctly in the Quiz is marked wrong. A model drifts
# mid-answer now and then, and the check is the only thing that notices.
#
# Every **letter** of every comma-separated variant must be Cyrillic, and each
# language must not hold the other's own letters. Only letters are checked:
# the deck already holds `цікавий; дивний`, `последствий/шума.` and the stress
# mark in `экзубе́рантный`, all of them right, and a list of permitted
# punctuation would have dropped every one (the ticket proposed one; the
# measurement against the 652 local cards is what changed it). A variant that
# fails is **dropped, never repaired**: guessing which letter was meant is how
# a wrong word gets saved as a confident one.
FOREIGN_LETTERS = {
    "ukr": frozenset("ыёъэЫЁЪЭ"),   # Russian only: Ukrainian has е and є, no э
    "rus": frozenset("єїґіЄЇҐІ"),   # Ukrainian only
}
# ʼ (U+02BC) is the proper Ukrainian apostrophe (предʼявляти) and Unicode files
# it as a letter, so it is let through by name.
APOSTROPHE_LETTERS = frozenset("ʼ")
SCRIPT_LANGUAGE_NAMES = {"ukr": "Ukrainian", "rus": "Russian"}


def script_problem(variant, lang):
    """Why one translation variant is in the wrong alphabet, or None if fine.

    Pure, so the rule is tested on plain strings. `lang` is a `GOOGLE_LANGS`
    key ("ukr" / "rus").
    """
    foreign = FOREIGN_LETTERS.get(lang, frozenset())
    for ch in variant:
        if not ch.isalpha() or ch in APOSTROPHE_LETTERS:
            continue                # punctuation, digits, stress marks, ʼ
        if not "\u0400" <= ch <= "\u04ff":     # the Cyrillic block
            return f"not Cyrillic: {ch!r} (U+{ord(ch):04X})"
        if ch in foreign:
            return f"not a {SCRIPT_LANGUAGE_NAMES.get(lang, lang)} letter: {ch!r}"
    return None


def checked_translations(pos_translations, lang, provider, word):
    """A translator's answer with every wrong-alphabet variant removed (#544).

    `pos_translations` is a fetcher's `{pos: [term, ...]}`. A part of speech
    left with no variants goes too, so an answer whose every variant failed
    comes back empty -- which `lookup_word()` already treats as the translator
    having found nothing, and moves on to the next one (#353). Each drop is a
    `TRANSLATE-DROPPED` line in `dict.log`, so how often each provider does
    this can be counted.
    """
    kept = {}
    for pos, terms in (pos_translations or {}).items():
        good = []
        for term in terms:
            problem = script_problem(term.strip(), lang)
            if problem:
                # Logged with the API code ("uk"), as the TRANSLATE line
                # beside it is, so the two read alike in dict.log.
                applog.translation_dropped(word, provider,
                                           GOOGLE_LANGS.get(lang, lang), pos,
                                           term, problem)
            else:
                good.append(term)
        if good:
            kept[pos] = good
    return kept


def _google_dictionary(word, target):
    """
    Fetch dictionary-style translations for an English word from Google
    Translate (dt=bd returns entries grouped by part of speech).
    Returns e.g. {'noun': ['біг', ...], 'verb': ['бігати', ...]};
    words Google has no dictionary entry for fall back to
    {'other': [plain translation]}.
    """
    params = {
        "client": "gtx", "sl": "en", "tl": target, "hl": "en",
        "dt": ["t", "bd"], "q": word,
    }
    resp = requests.get(GOOGLE_TRANSLATE_URL, params=params,
                        headers=HEADERS, timeout=10)
    resp.raise_for_status()
    data = resp.json()

    pos_translations = {}
    if len(data) > 1 and data[1]:
        for entry in data[1]:
            pos = (entry[0] or "other").lower()
            terms = [t for t in (entry[1] or []) if t][:MAX_TRANSLATIONS]
            if terms:
                pos_translations[pos] = terms

    if not pos_translations:
        plain = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
        if plain and plain.lower() != word.lower():
            pos_translations["other"] = [plain]
    return pos_translations


# --- Provider selection (issues #20 / #21) -----------------------------------
# The Settings popup lets the user pick a translator (Google / Bing) and an
# explanatory dictionary (Oxford / Merriam-Webster). Each option maps to one
# fetcher below, all sharing the contracts of the original Google and Reverso
# fetchers, so lookup_word() can treat every provider the same way.

# Bing's own web endpoints (bing.com/ttranslatev3, tlookupv3) reject
# non-browser TLS clients, so the Bing fetcher talks to the same Microsoft
# Translator engine the way the Edge browser's built-in translate feature
# does: a short-lived anonymous JWT from edge.microsoft.com, then the
# official dictionary/translate API. Verified to return exactly the same
# results as the bing.com translator page.
EDGE_AUTH_URL = "https://edge.microsoft.com/translate/auth"
BING_API_BASE = "https://api.cognitive.microsofttranslator.com"

# Microsoft's coarse POS tags -> the names used across the app's cards.
BING_POS = {"NOUN": "noun", "VERB": "verb", "ADJ": "adjective", "ADV": "adverb"}

# Auth tokens last ~10 minutes; cache one per process and renew early.
_bing_token = {"jwt": None, "expires": 0.0}


def _bing_auth_token():
    """Anonymous Microsoft Translator JWT (the Edge-translate auth flow)."""
    now = time.time()
    if _bing_token["jwt"] and now < _bing_token["expires"]:
        return _bing_token["jwt"]
    resp = requests.get(EDGE_AUTH_URL, headers=HEADERS, timeout=10)
    resp.raise_for_status()
    jwt = resp.text.strip()
    if not jwt:
        raise ValueError("Empty Microsoft Translator auth token")
    _bing_token.update(jwt=jwt, expires=now + 8 * 60)
    return jwt


def _bing_api(path, word, target):
    """One Microsoft Translator API call, retried once on a stale token."""
    for attempt in (1, 2):
        resp = requests.post(
            f"{BING_API_BASE}/{path}",
            params={"api-version": "3.0", "from": "en", "to": target},
            headers={**HEADERS, "Authorization": "Bearer " + _bing_auth_token()},
            json=[{"Text": word}],
            timeout=10,
        )
        if resp.status_code == 401 and attempt == 1:
            _bing_token["expires"] = 0.0  # token died early — mint a new one
            continue
        resp.raise_for_status()
        return resp.json()


def _bing_dictionary(word, target):
    """
    Bing Translator dictionary lookup (issue #21), grouped by part of speech —
    same contract as _google_dictionary(): {'noun': ['дім', ...], ...}.
    Words without a dictionary entry fall back to a plain translation under
    'other', mirroring the Google fetcher.
    """
    data = _bing_api("dictionary/lookup", word, target)

    pos_translations = {}
    for translation in data[0].get("translations", []):  # confidence-ordered
        pos = BING_POS.get((translation.get("posTag") or "").upper(), "other")
        term = translation.get("displayTarget")
        if not term:
            continue
        terms = pos_translations.setdefault(pos, [])
        if term not in terms and len(terms) < MAX_TRANSLATIONS:
            terms.append(term)

    if not pos_translations:
        data = _bing_api("translate", word, target)
        plain = (data[0]["translations"][0].get("text") or "").strip()
        if plain and plain.lower() != word.lower():
            pos_translations["other"] = [plain]
    return pos_translations


OXFORD_URL = "https://www.oxfordlearnersdictionaries.com/definition/english/{slug}"
# One Oxford entry page covers one part of speech (run -> run_1 is the verb,
# run_2 the noun), so a lookup may fetch a couple of sibling entry pages.
OXFORD_MAX_PAGES = 3


def _oxford_page_definitions(soup):
    """(pos, definitions, examples) of one Oxford Learner's entry page.

    Examples come from the same walk as the definitions (#225), because they live
    in the same place: every `ul.examples` sits inside an `li.sense`, never
    outside one, so a sense's sentences belong to it exactly as its definition
    does. Collecting them separately would mean a second pass over a page — or
    worse, a second fetch of it.

    A **descendant** selector, not `.sense > .def`. Oxford wraps a sense's
    definition in a `span.sensetop` whenever that sense carries extra furniture
    at the top of it — always on a single-sense entry, and on the first sense of
    many multi-sense ones. The definition is then a *grandchild* of `.sense`, and
    a direct-child selector walks straight past it:

        punctual   li.sense > span.sensetop > span.def   <- missed by `>`
        incentive  li.sense > span.def                   <- found by `>`

    Two failures came out of that, and the second is the worse one. A
    single-sense word returned no definition at all — 143 of the 360 words in
    `seed_words.py`, including `punctual`, `resign` and `algorithm`. And a
    multi-sense word could lose its *primary* sense while keeping a later one:
    `hedge` was defined only as a financial instrument, never as a row of
    bushes, which is a confidently wrong card rather than an empty one.

    It stayed hidden because `lookup_word()` falls back to Reverso's dictionary
    when this one returns nothing, and Reverso answers from a developer's
    machine. Only PythonAnywhere, where Reverso is IP-blocked, showed the words
    arriving with no explanation.
    """
    pos_el = soup.select_one(".webtop .pos")
    pos = _oxford_poses(pos_el.get_text(strip=True).lower()) if pos_el else ["other"]
    defs = _capped(soup.select(".sense .def"), MAX_DEFINITIONS)
    # Oxford gives a popular word dozens of sentences — 41 for one of #203's
    # words — so this is trimming, not scraping. Its order is kept: the first
    # examples belong to the first sense, which is the one most likely wanted.
    examples = _capped(soup.select(".sense ul.examples > li"), MAX_EXAMPLES,
                       text=_oxford_example_text)
    return pos, defs, examples


def _oxford_poses(text):
    """The parts of speech one Oxford entry covers (#228).

    Usually one, but an entry can carry several: `both` is headed
    "determiner, pronoun" and `hello` "exclamation, noun", and its definitions
    belong to all of them. Splitting on the comma is what makes those entries
    matchable at all — the whole label was previously used as a single key, and
    `determiner,pronoun` matches nothing any translator ever reports.

    (`strip=True` with no separator is why the comma has no space after it here:
    BeautifulSoup joins the stripped strings directly. Splitting is robust to
    either, so the mangling is left alone rather than papered over.)
    """
    return [part.strip() for part in text.split(",") if part.strip()] or ["other"]


def _oxford_example_text(item):
    """One Oxford example, without its grammar-pattern label.

    An example may carry a `span.cf` before the sentence — the pattern being
    illustrated, e.g. `be hedged (with something)`. Beside a dictionary heading
    that is useful; on a flashcard it reads as a broken sentence:

        be hedged (with something) His religious belief was always hedged...

    So only the `span.x` is taken. It falls back to the whole item when there is
    no `.x`, because an example is still worth having if Oxford changes how it
    wraps one.
    """
    sentence = item.select_one(".x")
    return _node_text(sentence or item)


def _capped(elements, limit, text=None):
    """The text of `elements`, de-duplicated, in order, at most `limit` of them.

    `text` extracts one element's string; the default takes all of it.
    """
    read = text or _node_text
    out = []
    for el in elements:
        value = read(el)
        if value and value not in out:
            out.append(value)
        if len(out) >= limit:
            break
    return out


def _oxford_entry_href(slug):
    r"""Matches a related-entries link that is *another entry of this word* (#231).

    Oxford's internal slug for a homograph is not the shape the link asks for.
    `do` links to `do1_1`, `do1_2`, `do1_3`; `can_2` answers at `can2_1`. The
    first version of this matched `{slug}_\d+` only, which is why a lookup of
    `do` came back explained as an abbreviation: the three real entries were
    linked from the page and none of them matched.

    Deliberately still narrow. `do`'s box also offers `ditto_1`, `do-in`,
    `do-up` and `to-do`, and none of those is the word being looked up.
    """
    return re.compile(rf"/definition/english/{re.escape(slug)}\d*(_\d+)?$")


def _fetch_oxford_entry(word):
    """
    `(definitions, examples)` from Oxford Learner's Dictionaries, each
    `{pos: [text, ...]}` — issue #21 for the definitions, #225 for the examples.

    Most words answer on the bare slug and link their other parts of speech
    from the page's 'Other results' box. **A word whose senses differ in
    pronunciation or origin does not** (#231): Oxford numbers those entries and
    lets the bare slug 404, so `can`, `lead`, `tear`, `wind`, `row`, `close`,
    `minute`, `live` and `content` all returned nothing at all. Measured on 28
    August: ten of thirty-eight common words, not the two the ticket was filed
    about.

    Two mechanisms, because neither covers the other's case:

    * **the bare slug 404s** -> the entries are at `word_1`, `word_2`, ...,
      which are probed until one 404s. Following links cannot do this job:
      `can_1`'s own related-entries box is **empty**, so nothing on it leads to
      `can_2`.
    * **the bare slug answers, but with a minor entry** -> `do` is the
      abbreviation, and its real entries are linked as `do1_1`. That is what
      `_oxford_entry_href()` widened the pattern for.

    An ordinary word costs exactly what it did before: one request, no links
    that match, no probing. An unknown word costs one extra (`qwertyzzz_1`
    404s and the loop stops).

    Both halves come from **one** pass over those pages. Definitions and
    examples live in the same `li.sense`, and an Oxford lookup is already up to
    three HTTP requests — asking twice, once for each, would double that to
    collect text we had in hand the first time.

    A part of speech with examples but no definition is still recorded. That is
    rare, but the two are independent and there is no reason to throw away
    sentences because the definition did not parse.
    """
    slug = quote(word.strip().lower().replace(" ", "-"))
    definitions, examples = {}, {}
    # Keyed on the URL that **answered**, not the one that was asked for:
    # `can_2` answers at `can2_1` and an ordinary word's `_1` redirects back to
    # its bare page, so asking-side keys would fetch the same entry twice.
    fetched = set()

    def collect(page):
        # One entry can head several parts of speech (#228), and its text belongs
        # to each of them — the page does not separate which sense is which.
        poses, defs, exs = _oxford_page_definitions(page)
        for pos in poses:
            if defs:
                definitions.setdefault(pos, defs)
            if exs:
                examples.setdefault(pos, exs)

    def fetch(url):
        """One entry page, collected. Its soup, or None when there is none.

        The soup comes back so the caller can read the page's own links
        without asking for it twice -- an ordinary word must still cost one
        request, which is the whole reason this fix is free for the words that
        already worked.
        """
        if len(fetched) >= OXFORD_MAX_PAGES:
            return None
        try:
            resp = requests.get(url, headers=HEADERS, timeout=10)
        except requests.RequestException:
            return None         # what is already collected is still useful
        if resp.status_code == 404:
            return None
        try:
            resp.raise_for_status()
        except requests.RequestException:
            return None
        landed = resp.url.split("?")[0]
        soup = BeautifulSoup(resp.text, "lxml")
        if landed in fetched:
            return soup         # the same entry by another name, already read
        fetched.add(landed)
        collect(soup)
        return soup

    soup = fetch(OXFORD_URL.format(slug=slug))
    if soup is None:
        # The bare slug is not there. Numbered entries are, contiguously, so
        # the first miss ends the run -- and the page cap ends it either way,
        # which is what stops `qwertyzzz` costing more than one extra request.
        number = 1
        while len(fetched) < OXFORD_MAX_PAGES:
            if fetch(OXFORD_URL.format(slug=f"{slug}_{number}")) is None:
                break
            number += 1
        return definitions, examples

    # The bare slug answered. Its siblings are linked from the page, and the
    # answer may still be a minor entry with the real ones beside it.
    entry_href = _oxford_entry_href(slug)
    for link in soup.select("#relatedentries a"):
        href = (link.get("href") or "").split("?")[0]
        if not entry_href.search(href):
            continue
        if len(fetched) >= OXFORD_MAX_PAGES:
            break
        fetch(href)
    return definitions, examples


def _fetch_oxford_definitions(word):
    """English definitions from Oxford, by part of speech (issue #21).

    The **shared dictionary-backend contract**: the same `{pos: [defs]}` shape
    `_fetch_definitions()` (Reverso) and `_fetch_merriam_webster_definitions()`
    return, which is what lets `_dictionary_backend()` treat every provider the
    same way. Kept as its own function for that reason — `lookup_word()` reaches
    past it to `_fetch_oxford_entry()` when Oxford is the chosen dictionary,
    because Oxford is the only one of the three that also has examples (#225).
    """
    return _fetch_oxford_entry(word)[0]


MERRIAM_WEBSTER_URL = "https://www.merriam-webster.com/dictionary/{word}"


def _fetch_merriam_webster_definitions(word):
    """
    English definitions from Merriam-Webster (issue #21), grouped by part of
    speech — same contract as the Reverso _fetch_definitions(). Unlike
    Oxford, one page carries every entry (run: verb, noun, adjective).
    """
    url = MERRIAM_WEBSTER_URL.format(word=quote(word.strip().lower()))
    resp = requests.get(url, headers=HEADERS, timeout=10)
    if resp.status_code == 404:
        return {}  # M-W answers unknown words with a 404 suggestions page
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")

    definitions = {}
    for entry in soup.select("div[id^=dictionary-entry]"):
        pos_el = (entry.select_one(".parts-of-speech a")
                  or entry.select_one(".parts-of-speech"))
        if pos_el is None:
            continue
        # 'verb (2 of 3)' -> 'verb'
        pos = pos_el.get_text(" ", strip=True).split()[0].lower()
        defs = definitions.setdefault(pos, [])
        for sense in entry.select(".dtText"):
            text = _readable(_node_text(sense).lstrip(":"))
            if text and text not in defs:
                defs.append(text)
            if len(defs) >= MAX_DEFINITIONS:
                break
    return {pos: defs for pos, defs in definitions.items() if defs}


# --- licensed translators (#353) -----------------------------------------
#
# `_google_dictionary()` and `_bing_dictionary()` above are **retired**, not
# deleted. They call endpoints nobody offered us -- the URL Google's own web
# page uses, and the token flow Edge's built-in translator uses -- and #348 is
# both of them being withdrawn on the same day. They stay in the file because
# deleting them would hide that history, and because the response-shaping in
# them is what these fetchers had to match. Nothing selects them: they are not
# in `TRANSLATORS`, so they cannot be chosen or stored.
#
# What every fetcher returns is `{pos: [terms]}` -- the contract
# `lookup_word()` builds cards from, and the one `save_flashcard()` dedupes on
# (#101's word + part of speech).

LANGUAGE_NAMES = {"uk": "Ukrainian", "ru": "Russian"}

# The model for the translation call. Its own constant beside `SPLIT_MODEL`
# rather than a shared one: two features agreeing on a model today are still
# two decisions, which is the reason `textgen.TEXT_MODEL` exists separately as
# well. Haiku follows the precedent both of those set -- a word into two
# languages is not a task that needs a larger model.
TRANSLATE_MODEL = "claude-haiku-4-5-20251001"

# A dozen terms across a few parts of speech, with room for Cyrillic. Bounded
# for the same reason every other model call in this project is.
TRANSLATE_MAX_TOKENS = 700

# The grouping the deck is built on. An enum rather than free text so the
# labels line up with what #228's `POS_SYNONYMS` already matches on, and so a
# model cannot invent a nineteenth part of speech.
TRANSLATE_POS = ("noun", "verb", "adjective", "adverb", "phrase", "other")

TRANSLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "part_of_speech": {"type": "string",
                                       "enum": list(TRANSLATE_POS)},
                    "translations": {"type": "array",
                                     "items": {"type": "string"}},
                },
                "required": ["part_of_speech", "translations"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["entries"],
    "additionalProperties": False,
}


def _claude_dictionary(word, target):
    """Translations grouped by part of speech, from Claude (#353).

    **Structured outputs, not a fenced reply.** `_split_glued_translations()`
    in this same file asks for JSON in prose and strips ``` fences before
    `json.loads()` -- which works, and is a parsing problem that does not need
    to exist. `output_config.format` makes the schema the contract, so a
    malformed answer stops being a failure mode.
    """
    import anthropic

    language = LANGUAGE_NAMES.get(target, target)
    prompt = (
        f"Translate the English word or expression below into {language}, for "
        "a B2-C1 learner's flashcard.\n\n"
        f"    {promptdata.wrap('word', word)}\n\n"
        "Group the translations by the part of speech the English word has in "
        f"that sense, at most {MAX_TRANSLATIONS} per part of speech, most "
        "common first. Give only the parts of speech this word actually has: "
        "one entry is the normal answer and several is unusual. Use 'phrase' "
        "for a multi-word expression and 'other' only when nothing else fits. "
        "Translate the word itself -- no explanations, no transliteration, no "
        "articles and no 'to' before a verb.\n\n"
        f"{promptdata.rule('word')}"
    )
    # #664. Any failure of the call itself is this provider failing, and
    # `lookup_word()` moves on from a provider that fails -- but only for the
    # exception types it lists, which are the scraped providers' types.
    # Anthropic's `APIError` is none of them, so a revoked key escaped the
    # lookup and its text reached the page. Re-raised as `RuntimeError`, which
    # the loop does catch, rather than widening the loop to `Exception`: there
    # that would also swallow a plain bug in any provider's parsing code.
    # The original stays chained, and its text in the message, for the log.
    try:
        client = anthropic.Anthropic()
        with applog.Timer() as timer:
            message = client.messages.create(
                model=TRANSLATE_MODEL,
                max_tokens=TRANSLATE_MAX_TOKENS,
                messages=[{"role": "user", "content": prompt}],
                output_config={"format": {"type": "json_schema",
                                          "schema": TRANSLATE_SCHEMA}},
            )
    except Exception as error:
        raise RuntimeError(f"Claude did not answer: {error}") from error
    applog.model_usage(applog.USAGE_TRANSLATE, TRANSLATE_MODEL, message,
                       timer.ms)
    text = next((b.text for b in message.content if b.type == "text"), "")
    data = json.loads(text)

    pos_translations = {}
    for entry in data.get("entries", []):
        pos = (entry.get("part_of_speech") or "other").lower()
        terms = [t.strip() for t in entry.get("translations", [])
                 if isinstance(t, str) and t.strip()][:MAX_TRANSLATIONS]
        if terms:
            pos_translations.setdefault(pos, terms)
    return pos_translations


# The free and paid tiers are different hosts and a key works on one only, so
# the free host is tried first and a 403 moves on rather than failing.
DEEPL_URLS = ("https://api-free.deepl.com/v2/translate",
              "https://api.deepl.com/v2/translate")


def _deepl_dictionary(word, target):
    """DeepL (#353) -- a plain translation, so everything lands under `other`.

    DeepL translates; it does not classify. That is the same shape
    `_google_dictionary()` already fell back to for a word with no dictionary
    entry, and `lookup_word()` has always handled it -- a card with one part of
    speech rather than several. It is also why DeepL is not the default despite
    being the cheapest of the four.
    """
    key = os.environ.get("DEEPL_API_KEY", "")
    refused = None
    for url in DEEPL_URLS:
        resp = requests.post(
            url, headers={"Authorization": f"DeepL-Auth-Key {key}"},
            data={"text": word, "source_lang": "EN",
                  "target_lang": target.upper()}, timeout=10)
        if resp.status_code == 403:
            refused = resp
            continue
        resp.raise_for_status()
        found = resp.json().get("translations") or []
        plain = ((found[0].get("text") if found else "") or "").strip()
        return ({"other": [plain]}
                if plain and plain.lower() != word.lower() else {})
    if refused is not None:
        refused.raise_for_status()
    return {}


GOOGLE_CLOUD_URL = "https://translation.googleapis.com/language/translate/v2"


def _google_cloud_dictionary(word, target):
    """Google Cloud Translation (#353) -- the licensed version of what
    `_google_dictionary()` was scraping.

    Like DeepL it returns a string rather than a grouping, so the result lands
    under `other`.
    """
    resp = requests.post(
        GOOGLE_CLOUD_URL,
        params={"key": os.environ.get("GOOGLE_TRANSLATE_API_KEY", "")},
        data={"q": word, "source": "en", "target": target, "format": "text"},
        timeout=10)
    resp.raise_for_status()
    found = (resp.json().get("data") or {}).get("translations") or []
    plain = ((found[0].get("translatedText") if found else "") or "").strip()
    return {"other": [plain]} if plain and plain.lower() != word.lower() else {}


MS_API_BASE = "https://api.cognitive.microsofttranslator.com"


def _microsoft_dictionary(word, target):
    """Microsoft Translator (#353) -- the only one of the four whose dictionary
    endpoint returns parts of speech natively.

    The same endpoint and the same `posTag` mapping `_bing_dictionary()` used;
    what changed is the credential. That one minted an anonymous token through
    Edge's browser flow, which is what #348 found withdrawn. This one sends a
    subscription key, which is the supported way to reach the same API.
    """
    def call(path):
        headers = {"Ocp-Apim-Subscription-Key":
                   os.environ.get("MS_TRANSLATOR_KEY", ""),
                   "Content-Type": "application/json"}
        # Required for a regional resource and rejected by a global one, so it
        # is sent only when configured.
        region = os.environ.get("MS_TRANSLATOR_REGION", "").strip()
        if region:
            headers["Ocp-Apim-Subscription-Region"] = region
        resp = requests.post(f"{MS_API_BASE}/{path}",
                             params={"api-version": "3.0", "from": "en",
                                     "to": target},
                             headers=headers, json=[{"Text": word}], timeout=10)
        resp.raise_for_status()
        return resp.json()

    pos_translations = {}
    for entry in call("dictionary/lookup")[0].get("translations", []):
        pos = BING_POS.get((entry.get("posTag") or "").upper(), "other")
        term = entry.get("displayTarget")
        if not term:
            continue
        terms = pos_translations.setdefault(pos, [])
        if term not in terms and len(terms) < MAX_TRANSLATIONS:
            terms.append(term)

    if not pos_translations:
        plain = ((call("translate")[0]["translations"][0].get("text"))
                 or "").strip()
        if plain and plain.lower() != word.lower():
            pos_translations["other"] = [plain]
    return pos_translations


class Translator(NamedTuple):
    """One way to translate a word, and what a deployment needs to use it.

    The fetcher is held **by name** and resolved through `fetch`, not stored as
    the function object. Storing the object captures it at import time, which
    silently breaks the property the dispatch below has always promised: that
    monkeypatching a single fetcher is picked up. The first version of this
    registry did store the object, and the suite caught it -- every test that
    stubs `_claude_dictionary` was still reaching the real one.
    """
    slug: str
    label: str
    fetch_name: str
    key_env: str
    groups_by_pos: bool
    # What the lookup panel's heading calls it (#384). The label is the
    # Settings panel's business and says the product's whole name; a heading
    # reading "Look up a word (Google Cloud Translation + Oxford Learner's
    # Dictionaries)" is a sentence, not a title. Defaults to the label, so a
    # provider whose name is already short adds nothing.
    short: str = ""

    @property
    def fetch(self):
        return globals()[self.fetch_name]

    @property
    def name(self):
        """The short name if there is one, else the label."""
        return self.short or self.label


# **One declaration.** The Settings panel, the availability check and the
# dispatch all read this, so adding a fifth provider is one entry rather than
# one entry and three edits -- the rule `games.ACTIVITIES` follows for the
# activities (#253).
#
# Order is the order the panel offers them, and Claude leads because it is the
# only one that both licenses this use and returns the part-of-speech grouping
# the deck is built on.
TRANSLATORS = (
    Translator("claude", "Claude", "_claude_dictionary",
               "ANTHROPIC_API_KEY", True),
    Translator("microsoft", "Microsoft Translator", "_microsoft_dictionary",
               "MS_TRANSLATOR_KEY", True, "Microsoft"),
    Translator("deepl", "DeepL", "_deepl_dictionary",
               "DEEPL_API_KEY", False),
    Translator("google_cloud", "Google Cloud Translation",
               "_google_cloud_dictionary", "GOOGLE_TRANSLATE_API_KEY", False,
               "Google"),
)

TRANSLATOR_SLUGS = tuple(t.slug for t in TRANSLATORS)


def available_translators():
    """The providers this deployment is configured for, in panel order.

    Read from the environment at **call time**, never captured at import: the
    same rule `_generation_available()` follows for #237, and it is what lets a
    key be added without a code change and a test set one without reloading a
    module.

    Claude is also withdrawn while the paid features are paused (#663), which
    leaves a lookup to #349's dictionary-only card and its notice -- the answer
    #664 gives for a Claude that fails.
    """
    return tuple(t for t in TRANSLATORS if _configured(t))


def _configured(translator):
    if translator.key_env == "ANTHROPIC_API_KEY":
        return billing.claude_available()
    return bool(os.environ.get(translator.key_env, "").strip())


def translator(slug):
    """The named provider, or None."""
    return next((t for t in TRANSLATORS if t.slug == slug), None)


# Resolved at call time (not captured in a module-level dict) so tests can
# monkeypatch a single fetcher and the dispatch picks the replacement up.
def resolved_translator(translator_slug):
    """The translator that will actually answer, or None (#384).

    The stored choice when this deployment can use it, otherwise the first one
    it can -- `_translator_backend()`'s rule, returning the **entry** rather
    than the fetcher so a caller can read its name. None is a real answer: no
    key, no translator, and #349's dictionary-only card.

    Written once and read twice on purpose. The lookup panel's heading names
    the providers a lookup asks, and it used to pick the label itself out of
    the *available* list -- so an account whose choice had lost its key was
    served by another provider while the heading named none at all. A heading
    that resolves differently from the dispatch is a heading that lies on
    exactly the deployments this fallback exists for.
    """
    chosen = translator(translator_slug)
    available = available_translators()
    if chosen and chosen in available:
        return chosen
    return available[0] if available else None


def _translator_backend(translator_slug):
    """The fetcher for a chosen provider, falling back to what is configured.

    A stored choice whose key has since been removed falls through to the first
    available provider rather than failing every lookup -- and when nothing is
    configured this returns **None**, which `lookup_word()` reads as "no
    translator" and answers with #349's dictionary-only card.
    """
    chosen = resolved_translator(translator_slug)
    return chosen.fetch if chosen else None


# --- is this a real word? (#258) -----------------------------------------
#
# *Real or fake* invents words with a trigram model trained on the deck, and a
# model trained on English sometimes produces English. #132's filters ask "does
# the **deck** know this word", and the deck knows about 2,500 words -- so the
# gap they cannot close is exactly the rare end of English, where the model
# collides with words like `bailment`.
#
# This is the other end: the learner disputes a word and a real lexicon settles
# it. **Positive-only.** A hit is strong evidence a word is real; a miss is
# evidence of nothing, and nothing here may ever report "confirmed invented".
WIKTIONARY_API = "https://en.wiktionary.org/w/api.php"
WIKTIONARY_ENTRY = "https://en.wiktionary.org/wiki/{word}#English"

# Wikimedia asks for a User-Agent that identifies the application rather than
# imitating a browser, and rate-limits what looks like a scraper. `HEADERS`
# above is a browser string, which is right for the sites that only answer
# browsers and wrong here.
WIKTIONARY_HEADERS = {
    "User-Agent": "KuantorFlow/1.0 (language-learning app; "
                  "https://github.com/Kuantor/kuantorflow)",
}


WIKTIONARY_DEFINITION_API = (
    "https://en.wiktionary.org/api/rest_v1/page/definition/{word}")

# The licence the text arrives under, asked of the site itself
# (`action=query&meta=siteinfo&siprop=rightsinfo`) rather than remembered.
# Named here because a credit that does not name a licence is not attribution.
WIKTIONARY_LICENCE = "CC BY-SA 4.0"
WIKTIONARY_LICENCE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"


def wiktionary_link(word):
    """The English section of a word's entry.

    One builder, two callers: #258 hands the learner this link beside a
    confirmation, and #390's credit points at it. It is also why a card stores
    only which dictionary answered and no URL -- the link is derivable, and a
    stored copy of a derivable thing is a second thing to keep right.
    """
    slug = (word or "").strip().lower().replace(" ", "_")
    return WIKTIONARY_ENTRY.format(word=quote(slug))


def _wiktionary_has_english(word):
    """Whether Wiktionary holds an **English** entry for `word` (#258).

    True / False / None, and the None is the point: a page that could not be
    fetched is not a page that does not exist. A checker that collapsed those
    two would tell a learner their word was invented because Wikimedia was
    rate-limiting us.

    `==English==` in the wikitext, not merely a page: Wiktionary is
    multilingual, and `splusive` may one day be a word in some other language
    without becoming one here.

    Measured against #258's own word lists: every rare real word it names --
    `bailment`, `estoppel`, `subrogation`, `replevin`, `laches`, `demurrage`
    and the rest -- comes back yes, including the four that neither Google's
    retired lookup nor Oxford could confirm; every invented word comes back no.
    Inflections (`stories`, `qualities`, `discovered`) are entries in their own
    right, so unlike Oxford this needs no headword rule.
    """
    params = {"action": "query", "prop": "revisions", "rvprop": "content",
              "rvslots": "main", "titles": word, "format": "json",
              "formatversion": "2"}
    try:
        resp = requests.get(WIKTIONARY_API, params=params,
                            headers=WIKTIONARY_HEADERS, timeout=10)
        resp.raise_for_status()
        pages = (resp.json().get("query") or {}).get("pages") or []
    except Exception:
        return None
    if not pages:
        return None
    page = pages[0]
    if page.get("missing"):
        return False
    try:
        text = page["revisions"][0]["slots"]["main"]["content"]
    except (KeyError, IndexError):
        return None
    return "==English==" in text


# How many titles go in one `action=query` request. Wikimedia's own limit for an
# anonymous client is 50, and a round asks for far fewer than that -- the cap is
# here so a caller with a long list cannot turn one request into a rejected one.
WIKTIONARY_TITLES_PER_REQUEST = 50


def wiktionary_pages(words):
    """Which of `words` Wiktionary has **any** page for (#389).

    A lower-cased set, or **None** when the lexicon could not be reached --
    the same three-state answer `_wiktionary_has_english()` gives, and for the
    same reason: a request that failed is not a word that does not exist, and a
    caller that collapsed the two would vet a round against silence.

    **Existence, not English**, which is what makes this cheap enough to run
    before every round: `titles=a|b|c` answers 50 words in one request of about
    3 KB, where the `==English==` test needs each page's wikitext and pulls
    ~89 KB for the same list. The two callers want different things. #258's
    `confirm_word()` renders a *verdict* to a learner, so it must be sure the
    entry is English. This one only decides whether to keep a generated string,
    and rejecting `mariable` because it is French costs nothing -- the
    generator is asked for another one, and `pseudowords()` already discards
    far more than it returns.

    That difference is also why nothing here writes to `confirmed_words`.
    Measured over 269 candidates from the production deck: 26 had a page and
    only 17 of those were English. That table is read back as "somebody already
    checked, it is real" (#258), so filling it from an existence test would have
    the app vouching for `concile` on the strength of a Dutch entry.
    """
    words = [w for w in {(w or "").strip().lower() for w in words} if w]
    if not words:
        return set()

    found = set()
    for start in range(0, len(words), WIKTIONARY_TITLES_PER_REQUEST):
        chunk = words[start:start + WIKTIONARY_TITLES_PER_REQUEST]
        params = {"action": "query", "titles": "|".join(chunk),
                  "format": "json", "formatversion": "2"}
        try:
            resp = requests.get(WIKTIONARY_API, params=params,
                                headers=WIKTIONARY_HEADERS, timeout=10)
            resp.raise_for_status()
            pages = (resp.json().get("query") or {}).get("pages") or []
        except Exception as error:
            # One failed chunk poisons the whole answer rather than returning a
            # partial one: a caller told "these three exist" from half a list
            # would offer the unchecked half as vetted.
            applog.word_vet_failed(len(words), error)
            return None
        for page in pages:
            if not page.get("missing"):
                found.add((page.get("title") or "").strip().lower())
    return found


def confirm_word(word):
    """Ask a real lexicon whether `word` is English (#258).

    Returns a dict the page can render directly:

    - `{"real": True, "source": ..., "link": ..., "definition": ...}`
    - `{"real": False}`  -- both lexicons answered and neither had it, which is
      **not** proof it was invented and must never be phrased as such;
    - `{"real": None}`   -- nothing could be reached. "Could not check", never
      "confirmed invented".

    Wiktionary first: it is free, needs no key, is licensed for reuse, and on
    #258's measurements has by far the best recall on the rare words a dispute
    is actually about. Only its **existence** is used and the learner is handed
    the link, so no CC BY-SA content is reproduced here.

    Oxford second, and only when Wiktionary has nothing: it is a *learner's*
    dictionary that omits technical vocabulary by design (#258 measured 71% of
    rare real words absent), so it is the weaker oracle for this job -- but it
    is free, already wired up, and when it does answer it answers with a
    definition written for exactly this reader. Asked about the headword too,
    since Oxford is keyed on those: a checker that reported `stories` as
    unknown because it never tried `story` would be worse than no checker.
    """
    word = (word or "").strip()
    if not word:
        return {"real": None}

    seen = _wiktionary_has_english(word)
    if seen:
        return {"real": True, "source": "Wiktionary",
                "link": wiktionary_link(word)}

    try:
        definitions = _fetch_oxford_definitions(word)
    except Exception:
        definitions = None
    if definitions:
        first = next((defs[0] for defs in definitions.values() if defs), None)
        return {"real": True, "source": "Oxford Learner's Dictionaries",
                "definition": first,
                "link": OXFORD_URL.format(
                    slug=quote(word.lower().replace(" ", "-")))}

    # Neither had it -- but only say so when both actually answered. Wiktionary
    # returning None is a failed request, and a failed request has no opinion.
    if seen is None and definitions is None:
        return {"real": None}
    return {"real": False}


def _wiktionary_sections(word):
    """The English sections of a word's entry, or `[]`.

    A word Wiktionary does not have answers 404, which is `[]` here and not an
    error -- #349's rule, that a lookup with no explanation is still a lookup.

    Case is the one wrinkle: Wiktionary distinguishes `polish` from `Polish`,
    so a capitalised query is retried in lower case rather than reported as a
    word nobody has. That costs a second request only on a miss, the way
    Oxford's probing does.
    """
    def ask(title):
        url = WIKTIONARY_DEFINITION_API.format(
            word=quote(title.replace(" ", "_")))
        resp = requests.get(url, headers=WIKTIONARY_HEADERS, timeout=10)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json().get("en") or []

    title = (word or "").strip()
    if not title:
        return []
    sections = ask(title)
    if sections is None and title != title.lower():
        sections = ask(title.lower())
    return sections or []


# A quotation opens with the year it was published. Nothing measured here has
# ever come back looking like one -- see `_wiktionary_usage_example()` -- and
# this is the belt to that braces: if the endpoint ever starts including
# quotations, the failure is fewer examples rather than a licensing problem.
WIKTIONARY_QUOTED = re.compile(r"^\s*(1[0-9]|20)\d\d\b")

# Below this a "sentence" is a phrase: `spotless shirt`, `sustainable economy`.
# They are true and useless -- nothing to read, and #235 cannot gap a sentence
# that is not one. Measured over 91 examples on 30 seeded words: 70 have five
# words and an initial capital, and the 21 that do not are all fragments.
WIKTIONARY_MIN_EXAMPLE_WORDS = 5


def _wiktionary_usage_example(html):
    """One example as text, or None if it is not one worth keeping (#390).

    **These are usage examples, not quotations, and the difference is the
    licence.** Wiktionary writes the two differently -- an editor's usage
    example is a `#:` line, usually `{{ux|en|...}}`, while a quotation from a
    published book is a `#*` line with a `quote-book` or `RQ:` template naming
    an author and a year. The first is the community's own writing under
    CC BY-SA, and copying it needs the same credit the definitions need; the
    second belongs to whoever wrote the book.

    **The endpoint returns only the first kind.** Measured against the
    wikitext: `thrive` has 3 usage examples and 9 quotations and answered with
    3; `reluctant` 2 and 7 and answered with 2; `sustainable` 1 and 6 and
    answered with 1. Then 91 examples across 30 seeded deck words, none of
    which looked like a quotation. So no per-example licence check is needed --
    but that is observed behaviour rather than a documented promise, which is
    what `WIKTIONARY_QUOTED` is for.
    """
    text = _readable(BeautifulSoup(html or "", "html.parser")
                     .get_text(" ", strip=True))
    if not text or WIKTIONARY_QUOTED.match(text):
        return None
    if len(text.split()) < WIKTIONARY_MIN_EXAMPLE_WORDS:
        return None
    # An initial capital is the cheapest test for "somebody wrote a sentence".
    # `to thrive upon hard work` is long enough and is still a phrase.
    return text if text[:1].isupper() else None


def _wiktionary_entry(word):
    """Wiktionary in the entry shape -- `(definitions, examples)` (#225, #390).

    Both halves from **one** pass over the sections, the way Oxford's fetcher
    takes both from one pass over its pages: the examples live inside the
    senses, so a second walk would be a second traversal of text already in
    hand.

    **The text is copied verbatim, and that is a licence decision rather than a
    matter of taste.** It arrives under CC BY-SA 4.0, which asks for a credit
    and binds *adaptations*: rewording or summarising a definition would make
    the card a derivative work. The only changes made here are the ones
    extraction forces -- the text comes as HTML and is turned into text, and
    what is past the caps every other backend applies is dropped.

    Examples are only ever collected for a part of speech that also produced a
    definition. Not tidiness: `lookup_word()` falls back to Reverso for
    *definitions* alone, so a card can end up carrying Reverso's explanation,
    and examples surviving that swap would be Wiktionary text on a card whose
    credit names somebody else.
    """
    definitions, examples = {}, {}
    for section in _wiktionary_sections(word):
        # Wiktionary capitalises them (`Noun`); Oxford does not. #228's
        # POS_SYNONYMS matches on the label, so the two have to agree on case
        # before they can disagree on wording.
        pos = (section.get("partOfSpeech") or "").strip().lower()
        if not pos:
            continue
        # A word with two etymologies has two sections for the same part of
        # speech, and they are the same card's senses -- so the caps are per
        # part of speech rather than per section.
        texts = definitions.setdefault(pos, [])
        sentences = examples.setdefault(pos, [])
        for sense in section.get("definitions") or []:
            if len(texts) >= MAX_DEFINITIONS:
                break
            text = _readable(BeautifulSoup(sense.get("definition") or "",
                                           "html.parser").get_text(" ", strip=True))
            if not text or text in texts:
                continue
            texts.append(text)
            for raw in sense.get("examples") or []:
                if len(sentences) >= MAX_EXAMPLES:
                    break
                sentence = _wiktionary_usage_example(raw)
                if sentence and sentence not in sentences:
                    sentences.append(sentence)

    definitions = {pos: t for pos, t in definitions.items() if t}
    examples = {pos: s for pos, s in examples.items() if s and pos in definitions}
    return definitions, examples


def _merriam_webster_entry(word):
    """Merriam-Webster in the entry shape — definitions, and no examples (#225).

    It does have examples on the page; extracting them is not this ticket's, and
    it is unreachable from PythonAnywhere anyway. Returning an empty second half
    keeps every dictionary backend the same shape, which is what lets
    `lookup_word()` have one seam instead of a branch per provider.
    """
    return _fetch_merriam_webster_definitions(word), {}


# Two providers, two names for the same part of speech (#228). Applied to
# **both** sides, so it does not matter which one uses which word — and only for
# matching: a card keeps the label its translator gave it, because that is what
# the learner sees on it.
#
# Built from what the providers actually emit over a 28-word survey covering
# content words, modals and function words:
#
#   Google  noun adjective verb adverb "auxiliary verb" pronoun preposition
#           conjunction particle interjection
#   Oxford  noun verb adjective adverb preposition pronoun conjunction
#           determiner exclamation "modal verb" other abbreviation
#
# Seven labels already agreed. These are the two pairs that did not, and each is
# one provider's word for the other's:
POS_SYNONYMS = {
    # Google's name for `must`, `can`, `should`. Oxford says "modal verb" and
    # calls `be` and `have` plain verbs, so nothing collides here.
    "auxiliary verb": "modal verb",
    # Google's name for `hello`, `ouch`. Oxford says "exclamation".
    "interjection": "exclamation",
}


def _pos_key(label):
    """The label to match a part of speech on, which is not what it is called."""
    return POS_SYNONYMS.get(label, label)


def _attach_dictionary_text(cards, definitions, examples, source=None):
    """Put each dictionary entry's explanation and examples on the right card.

    Matching used to be `if pos in cards` — exact string equality — which threw
    away text that had already been fetched whenever the two providers named the
    same part of speech differently. `must` was the demonstration: Google reports
    an *auxiliary verb*, Oxford a *modal verb*, so Oxford's definition was
    discarded **and** Google's card was left blank. One mismatch, two losses.

    **No card is created or removed here** (#228). A translation is enough to
    keep a card, so a part of speech the dictionary has nothing for keeps its
    translations and simply carries no English text.

    `source` names the dictionary the text came from and is stamped on exactly
    the cards that receive text, per field: `explanation_source` beside an
    explanation, `examples_source` beside examples (#390). It travels with the
    text and never on its own, and the two are separate because a learner edits
    them separately -- rewriting a definition leaves the dictionary's sentences
    untouched, and a single column could only be wrong about one of them.
    Wiktionary's licence needs a credit, and a credit needs something that
    remembers what to credit.
    """
    # canonical label -> the card to put that text on. First wins, so a card
    # whose own label matches exactly is never displaced by a synonym.
    index = {}
    for pos in cards:
        index.setdefault(_pos_key(pos), pos)

    unplaced = []
    for pos in sorted(set(definitions) | set(examples)):
        target = index.get(_pos_key(pos))
        if target is None:
            unplaced.append(pos)
            continue
        if pos in definitions:
            cards[target]["explanation_en"] = "; ".join(definitions[pos])
            cards[target]["explanation_source"] = source
        # A list, not a joined string: `examples_en` is one of utils.LIST_FIELDS
        # and is stored as JSON, so the card page shows separate sentences.
        if pos in examples:
            cards[target]["examples_en"] = examples[pos]
            cards[target]["examples_source"] = source

    # The `other` card can never match anything, by construction: it is what
    # _google_dictionary() falls back to when Google has no dictionary entry, so
    # it is not a part of speech at all. One unplaced dictionary entry is
    # therefore unambiguously its text — `overbook` is the case. More than one
    # and there is no way to tell which, so it keeps its translations only.
    if "other" in cards and len(unplaced) == 1:
        pos = unplaced[0]
        if pos in definitions:
            cards["other"]["explanation_en"] = "; ".join(definitions[pos])
            cards["other"]["explanation_source"] = source
        if pos in examples:
            cards["other"]["examples_en"] = examples[pos]
            cards["other"]["examples_source"] = source


class Dictionary(NamedTuple):
    """One EN->EN dictionary, and what a deployment needs to use it.

    The same shape as `Translator` above and for the same reasons: the fetcher
    is held **by name** so patching it is picked up, and `key_env` is read from
    the environment at call time rather than captured at import.

    `key_env` is None for a dictionary that needs no key. Oxford is one, which
    is why it is always offered and why `available_dictionaries()` can never
    come back empty -- unlike the translators, where "none configured" is a
    real state that #349 answers with a dictionary-only card.
    """
    slug: str
    label: str
    fetch_name: str
    key_env: str | None
    short: str = ""          # #384, as on Translator above

    @property
    def fetch(self):
        return globals()[self.fetch_name]

    @property
    def name(self):
        """The short name if there is one, else the label."""
        return self.short or self.label


# **One declaration**, read by the Settings panel and by the dispatch, the way
# TRANSLATORS is (#353) and ACTIVITIES before it (#253).
#
# **`MERRIAM_WEBSTER_API_KEY` gates the choice; it does not yet buy anything.**
# `_fetch_merriam_webster_definitions()` scrapes merriam-webster.com and sends
# no key anywhere, so setting that variable today unlocks a backend that is
# still a scraper and still answers 403 to PythonAnywhere's IPs (#110, verified
# 17 July 2026). It is named here rather than invented later because it is the
# variable the real thing will need, and #110 is what makes it mean something:
# the official API, and a choice between the Learner's and Collegiate
# dictionaries. Until that lands the honest reading of this entry is that
# Merriam-Webster is **off**, and the panel says so instead of letting a
# learner pick it and get a card with no explanation.
DICTIONARIES = (
    Dictionary("oxford", "Oxford Learner's Dictionaries",
               "_fetch_oxford_entry", None, "Oxford"),
    Dictionary("merriam-webster", "Merriam-Webster",
               "_merriam_webster_entry", "MERRIAM_WEBSTER_API_KEY"),
    # Keyless like Oxford, so it is always offered -- and unlike Oxford it is
    # here with permission (#390). It is also the only other dictionary
    # reachable from PythonAnywhere, which is what #365 left worth having: with
    # Merriam-Webster blocked there, Oxford was the deployment's single
    # explanatory source, and everything a card explains went with it.
    Dictionary("wiktionary", "Wiktionary", "_wiktionary_entry", None,
               "Wiktionary"),
)

DICTIONARY_SLUGS = tuple(d.slug for d in DICTIONARIES)


def available_dictionaries():
    """The dictionaries this deployment is configured for, in panel order.

    Read at **call time**, never captured at import -- `available_translators()`
    follows the same rule, and it is what lets a key be added without a code
    change and a test set one without reloading a module.
    """
    return tuple(d for d in DICTIONARIES
                 if not d.key_env or os.environ.get(d.key_env, "").strip())


def _dictionary_by_slug(slug):
    """The named dictionary, or None."""
    return next((d for d in DICTIONARIES if d.slug == slug), None)


def resolved_dictionary(explanatory_dictionary):
    """The dictionary that will actually answer, or None (#384).

    `_dictionary_backend()`'s rule, returning the entry so the panel can read
    its name. None only where nothing at all is configured, which cannot
    happen while Oxford needs no key -- and the backend still falls back to
    Oxford there rather than to nothing, since an explanation is most of a
    card's value (#349).
    """
    chosen = _dictionary_by_slug(explanatory_dictionary)
    available = available_dictionaries()
    if chosen and chosen in available:
        return chosen
    return available[0] if available else None


def _dictionary_backend(explanatory_dictionary):
    """The chosen dictionary, as a function returning `(definitions, examples)`.

    Entry-shaped rather than definitions-only since #225. That matters beyond
    tidiness: whatever this returns is the *only* thing `lookup_word()` calls, so
    it is also the seam the test suite stubs. An earlier attempt kept this
    returning `_fetch_oxford_definitions` and had `lookup_word()` reach past it to
    the richer fetcher — which meant a stubbed backend was bypassed and the
    offline tests silently made live requests to Oxford.

    A choice this deployment cannot use falls back to the first one it can
    (#365), which is what `_translator_backend()` does with a key that has been
    removed. The stored setting is **left alone** rather than coerced onto the
    fallback: a deployment that configures Merriam-Webster tomorrow should find
    the account still asking for it. #352 did coerce, but that was a provider
    being retired, which is a different thing from one not set up here.
    """
    chosen = resolved_dictionary(explanatory_dictionary)
    return chosen.fetch if chosen else _fetch_oxford_entry


def _provider_name(backend):
    """The site a backend actually talks to — what dict.log records (#30).
    Resolved from the function so an unknown setting is logged as the provider
    that really ran, not the one that was asked for."""
    return {
        _claude_dictionary: "claude",
        _microsoft_dictionary: "microsoft",
        _deepl_dictionary: "deepl",
        _google_cloud_dictionary: "google_cloud",
        # Retired (#353), and still named here: a log line from before the
        # change should keep reading as the provider that wrote it.
        _google_dictionary: "google",
        _bing_dictionary: "bing",
        _fetch_oxford_entry: "oxford",
        _merriam_webster_entry: "merriam-webster",
        _wiktionary_entry: "wiktionary",
        # The definitions-only fetchers, still reached directly: Reverso by
        # parse_reverso_word() (no longer lookup_word()'s fallback, #526),
        # Oxford by seed_topics.py --check-oxford.
        _fetch_oxford_definitions: "oxford",
        _fetch_merriam_webster_definitions: "merriam-webster",
        _fetch_definitions: "reverso",
    }.get(backend, getattr(backend, "__name__", "unknown"))


def lookup_word(word, topic=None, translator="google", explanatory_dictionary="oxford"):
    """
    Build flashcard entries (English→Ukrainian and English→Russian) with the
    selected providers (issue #20) — one card per part of speech, same shape
    as parse_reverso_word() produces.

    Translations come from the chosen translator backend, falling back to
    Google Translate when that backend fails or returns nothing (e.g. the
    provider is unreachable from the server). English definitions come from
    the chosen explanatory dictionary and nowhere else (#526: Reverso's
    dictionary was the fallback, and answered only off PythonAnywhere); a
    lookup without definitions is still useful, so definition failures never
    break the lookup.
    """
    overall = applog.Timer()
    # The chosen provider first, then the rest of what is configured (#353).
    # The old fallback was hard-coded to Google, which is exactly the coupling
    # that made one provider's withdrawal an outage; a list means a second
    # configured provider covers the first, and no list means no translator --
    # which is a state the app now survives, see below.
    chosen = _translator_backend(translator)
    order = ([chosen] + [t.fetch for t in available_translators()
                         if t.fetch is not chosen]) if chosen else []
    cards = {}  # pos -> entry dict

    for key, code in GOOGLE_LANGS.items():
        pos_translations = {}
        for attempt, fetch_translations in enumerate(order):
            primary = _provider_name(fetch_translations)
            error = None
            with applog.Timer() as timer:
                try:
                    pos_translations = fetch_translations(word, code)
                except (requests.RequestException, ValueError, KeyError,
                        IndexError, RuntimeError) as e:
                    # Wider than the old pair on purpose: these are four
                    # different providers' response shapes, and a key that has
                    # moved must degrade to the next one rather than 500.
                    pos_translations = {}
                    error = e
            # #544: every provider's answer passes the alphabet check here, so
            # none of them has to remember it.
            pos_translations = checked_translations(pos_translations, key,
                                                    primary, word)
            applog.translations_fetched(
                word, primary, code, len(pos_translations), timer.ms,
                error=error,
                **({"fallback_from": _provider_name(order[0])}
                   if attempt else {}))
            if pos_translations:
                break
        for pos, terms in pos_translations.items():
            entry = cards.setdefault(pos, {"word": word, "pos": pos, "topic": topic})
            entry[f"translation_{key}"] = ", ".join(terms)

    # Same rule as the Reverso parser: the untagged catch-all card is kept
    # only when no part of speech was identified at all.
    if len(cards) > 1:
        cards.pop("other", None)

    # The raise used to be here, *before* the dictionary was consulted at all,
    # so a translator outage threw away an explanation the app had not yet
    # asked for (#348 was exactly that: both translators down while Oxford
    # answered perfectly). It now happens below, once both halves are in.
    fetch_defs = _dictionary_backend(explanatory_dictionary)
    dictionary = _provider_name(fetch_defs)
    # Which dictionary the explanation is *from* (#390). Since #526 that is
    # always the one that was asked, because nothing else is; a card it could
    # not explain carries no text, so `_attach_dictionary_text()` credits it to
    # nobody.
    source = dictionary
    error = None
    examples = {}
    with applog.Timer() as timer:
        try:
            # One call, both halves (#225): a dictionary's examples come out of
            # the pages its definitions do, and Oxford already costs up to three
            # requests, so asking twice would double that for text we had.
            definitions, examples = fetch_defs(word)
        except (requests.RequestException, ValueError) as e:
            definitions, examples = {}, {}
            error = e
    applog.definitions_fetched(word, dictionary, len(definitions), timer.ms,
                               error=error)
    # No fallback when the dictionary has nothing (#526). Reverso's dictionary
    # used to answer here, but PythonAnywhere's IPs are blocked there, so it
    # filled gaps only on a developer's machine -- a word the chosen dictionary
    # cannot explain looked explained locally and arrived bare in production
    # (#221). It now gets no explanation everywhere.
    # #349. No translator answered, but the dictionary did: build the cards
    # from the dictionary's parts of speech instead, and leave the translation
    # fields empty.
    #
    # A deliberate inversion of the usual rule -- a card is normally created
    # per part of speech the *translator* found and takes its text from the
    # part of speech the *dictionary* found (#228). That stays true whenever a
    # translator answers. This is the fallback for when none does, and an
    # English explanation with examples is most of a card's value to a B2-C1
    # learner: refusing to save one because a different provider is rate-
    # limited throws away work already done.
    if not cards:
        for pos in sorted(set(definitions) | set(examples)):
            cards[pos] = {"word": word, "pos": pos, "topic": topic}
        # Same rule the translator half applies: the untagged catch-all is kept
        # only when nothing else was identified.
        if len(cards) > 1:
            cards.pop("other", None)
        if cards:
            applog.lookup_degraded(word, len(cards), dictionary)

    if not cards:
        # Both halves empty is still a failure -- there is nothing to make a
        # card from. The message names *why* rather than blaming the word:
        # "No translations found for 'scholar'" reads as "that word does not
        # exist", and it sent #348's investigation at the wrong provider.
        applog.lookup_failed(word, "no translations and no definitions")
        raise LearnerError(
            f"Could not look up '{word}': no translation service answered, "
            f"and {dictionary} has no entry for it either.")

    _attach_dictionary_text(cards, definitions, examples, source)

    applog.lookup_finished(word, len(cards), overall.ms)
    return list(cards.values())


def parse_google_word(word, topic=None):
    """
    Build flashcard entries from Google Translate's dictionary data — kept as
    a thin wrapper around lookup_word() with the default providers, for code
    (and tests) written before provider selection existed.
    """
    return lookup_word(word, topic=topic)


def _fill_missing_translation(entry):
    """
    If a card has only one of the Russian/Ukrainian translations, fill the
    other by machine-translating between the two (ru <-> uk).
    Failures are ignored — the card is still useful with one language.
    """
    rus, ukr = entry.get("translation_rus"), entry.get("translation_ukr")
    try:
        if rus and not ukr:
            entry["translation_ukr"] = _google_translate(rus, "ru", "uk") or None
        elif ukr and not rus:
            entry["translation_rus"] = _google_translate(ukr, "uk", "ru") or None
    except (requests.RequestException, ValueError):
        pass


def parse_reverso_word(word, topic=None):
    """
    Look up a word on Reverso Context (English→Ukrainian and English→Russian)
    and build flashcard entries — one per part of speech found, so e.g.
    'run' produces separate verb and noun cards. English definitions from
    Reverso's dictionary are attached to the matching cards, and a missing
    Russian/Ukrainian translation is filled via Google Translate.
    """
    cards = {}  # pos -> entry dict

    for key, lang in REVERSO_LANGS.items():
        try:
            pos_translations, examples = _fetch_reverso(word, lang)
        except requests.RequestException:
            continue  # keep the other language even if one lookup fails

        for pos, terms in pos_translations.items():
            entry = cards.setdefault(pos, {"word": word, "pos": pos, "topic": topic})
            entry[f"translation_{key}"] = ", ".join(terms)

            examples_en, examples_target = _match_examples(terms, examples)
            if not examples_target and len(pos_translations) == 1:
                # single-POS word: no need to disambiguate, take the top examples
                examples_en = [en for en, _ in examples[:MAX_EXAMPLES]]
                examples_target = [t for _, t in examples[:MAX_EXAMPLES]]
            if examples_target:
                entry[f"examples_{key}"] = examples_target
            if examples_en and "examples_en" not in entry:
                entry["examples_en"] = examples_en

    # Untagged translations are mostly inflected duplicates of the tagged
    # cards, so keep the catch-all card only when Reverso tagged nothing.
    if len(cards) > 1:
        cards.pop("other", None)

    if not cards:
        raise LearnerError(f"No Reverso results found for '{word}'")

    try:
        definitions = _fetch_definitions(word)
    except requests.RequestException:
        definitions = {}  # cards are still useful without definitions
    for pos, defs in definitions.items():
        if pos in cards:
            cards[pos]["explanation_en"] = "; ".join(defs)

    for entry in cards.values():
        _fill_missing_translation(entry)

    return list(cards.values())


SEPARATORS = (" — ", " – ", " - ", ": ")


def _entry_from_line(text, topic):
    """
    Turn one line of note text into an entry if it looks like
    'word — explanation' (also accepts -, – and : as separators).

    A Cyrillic right-hand side is a translation rather than an English
    explanation ('pursuit - преследование', #137), so it is stored in the
    matching translation field instead.
    """
    if not text:
        return None
    for sep in SEPARATORS:
        if sep in text:
            word, rest = text.split(sep, 1)
            word = word.strip()
            rest = rest.strip()
            if word and rest and len(word) <= 80:
                entry = {"word": word, "topic": topic}
                if _has_cyrillic(rest):
                    lang = _detect_cyrillic_lang(rest) or "rus"
                    entry[f"translation_{lang}"] = rest
                else:
                    entry["explanation_en"] = rest
                return entry
    return None


TEXT_NODES = ["p", "li", "td", "h1", "h2", "h3", "h4"]


def _mht_soup(data):
    """Decode an .mht (MIME HTML) byte payload and return its HTML as soup."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    msg = email.message_from_bytes(data, policy=policy.default)

    html = None
    for part in msg.walk():
        if part.get_content_type() == "text/html":
            html = part.get_content()
            break
    if html is None:
        raise LearnerError("No HTML content found in the MHT file")
    return BeautifulSoup(html, "lxml")


def _entries_from_soup(soup, topic):
    """Extract flashcard entries from 'word — explanation' lines in the soup.

    Used by parse_mht_file(); the review-popup path goes through
    _cards_from_lines(), which also understands Reverso copy-pastes.
    """
    entries = []
    seen_words = set()
    for node in soup.find_all(["p", "li", "td"]):
        text = _node_text(node)
        entry = _entry_from_line(text, topic)
        if entry and entry["word"].lower() not in seen_words:
            seen_words.add(entry["word"].lower())
            entries.append(entry)
    return entries


def _readable_text(soup):
    """The document's visible text, one line per block — shown in the review
    popup next to the parsed cards so the user can see the source."""
    lines = []
    for node in soup.find_all(TEXT_NODES):
        text = _node_text(node)
        if text:
            lines.append(text)
    if not lines:  # fallback for documents without those block tags
        raw = soup.get_text("\n", strip=True)
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return "\n".join(lines)


# --- Reverso copy-paste parsing (issue #134) --------------------------------
# OneNote .mht copy-pastes of Reverso dictionary entries have a fixed,
# colour-coded structure (one <p> per line):
#   <word> <POS ru/uk>     header — the POS <span> is coloured REVERSO_POS_COLOUR
#   N.                     sense marker
#   (context) English def  explanation   (#222C31)
#   English usage sentence example       (#546D79)
#   Cyrillic translation   ex_tr         (#0A6CC2)
#   концатенированные      translations  (#2E3C43) — glued together, no spaces
# One card is built per word+POS with all senses aggregated. The glued
# translation terms can't be split from the markup, so Claude splits them (per
# the issue); without an API key the whole line is kept as a single term.

REVERSO_POS_COLOUR = "#607D8B"
REVERSO_LINE_COLOURS = {
    "#0A6CC2": "ex_tr", "#2E3C43": "translations",
    "#222C31": "explanation", "#546D79": "example",
}
REVERSO_POS_MAP = {
    "существительное": "noun", "прилагательное": "adjective", "глагол": "verb",
    "наречие": "adverb", "местоимение": "pronoun", "предлог": "preposition",
    "союз": "conjunction", "числительное": "numeral",
    "междометие": "interjection", "причастие": "participle",
    "іменник": "noun", "прикметник": "adjective", "дієслово": "verb",
    "прислівник": "adverb", "займенник": "pronoun", "прийменник": "preposition",
    "сполучник": "conjunction", "числівник": "numeral",
    "вигук": "interjection", "дієприкметник": "participle",
}
_UK_ONLY = set("іїєґ")
_RU_ONLY = set("ыэъё")
SPLIT_MODEL = "claude-haiku-4-5-20251001"


def _p_colour(el):
    m = re.search(r"color:(#[0-9A-Fa-f]{6})", el.get("style") or "")
    return m.group(1).upper() if m else ""


def _reverso_header(p):
    """(word, pos_raw) if this <p> is a Reverso word/POS header, else None."""
    for s in p.find_all("span"):
        if _p_colour(s) == REVERSO_POS_COLOUR:
            pos = s.get_text(" ", strip=True)
            text = " ".join(p.get_text(" ", strip=True).split())
            word = text[: text.rfind(pos)].strip() if pos and pos in text else ""
            return (word, pos) if word and pos else None
    return None


def _new_sense():
    return {"explanation": None, "example": None, "ex_tr": None,
            "translations": None, "terms": None}


def _reverso_entries_from_lines(lines):
    """
    The Reverso state machine, shared by every notes format (#134, #137).

    `lines` are dicts describing one source line each:
      text    — the line's text (already whitespace-normalised)
      header  — (word, pos_raw) if the line opens a new word entry
      sense   — True if the line opens a new sense ("1.", "2.", …)
      field   — which sense field the text fills: explanation / example /
                ex_tr / translations (None = not part of an entry)
      terms   — translation terms already separated (plain text lists them one
                per line, so they need no AI splitting)

    Colour-coded formats (.mht, .docx) classify lines by the Reverso palette,
    plain text by its structure — the state machine itself is format-agnostic.

    Returns (entries, consumed): `consumed` is the set of line indices the
    machine claimed, so the caller can run the 'word — explanation' line parser
    over everything left over (a notes file may mix both styles, #137).
    """
    entries, entry, sense = [], None, None
    for i, line in enumerate(lines):
        text = line["text"]
        if not text:
            continue
        if line.get("header"):
            word, pos_raw = line["header"]
            entry = {"word": word, "pos_raw": pos_raw, "senses": [], "lines": [i]}
            entries.append(entry)
            sense = None
            continue
        if entry is None:
            continue
        field = line.get("field")
        if line.get("sense"):
            sense = _new_sense()
            entry["senses"].append(sense)
            entry["lines"].append(i)
        elif sense is None:
            # Reverso omits the "1." marker when a word has a single sense
            # (#137) — the first explanation line opens the sense implicitly.
            if field != "explanation":
                continue
            sense = _new_sense()
            entry["senses"].append(sense)
        if not field:
            continue
        entry["lines"].append(i)
        if line.get("terms"):
            sense["terms"] = (sense["terms"] or []) + line["terms"]
        elif sense.get(field) is None:
            sense[field] = _readable(text) if field == "explanation" else text

    entries = [e for e in entries if e["senses"]]
    consumed = {i for e in entries for i in e["lines"]}
    return entries, consumed


def _reverso_lines_from_soup(soup):
    """Classify an .mht document's lines by the Reverso colour palette.

    Only <p> ever carries the palette; <li>/<td> are included so plain notes
    keep reaching the 'word — explanation' parser as they always did.
    """
    lines = []
    for p in soup.find_all(["p", "li", "td"]):
        # The line as the learner will read it (#359). The header below is
        # parsed from the raw text instead: it matches on exact substrings
        # rather than being shown to anyone.
        text = _node_text(p)
        marker = bool(re.match(r"^\d+\.$", text))
        lines.append({
            "text": text,
            "header": _reverso_header(p),
            "sense": marker,
            # a bare "N." carries no content of its own, whatever its colour
            "field": None if marker else REVERSO_LINE_COLOURS.get(_p_colour(p)),
        })
    return lines


def _reverso_entries(soup):
    """[{word, pos_raw, senses:[…]}] for an .mht soup."""
    return _reverso_entries_from_lines(_reverso_lines_from_soup(soup))[0]


def _has_cyrillic(text):
    return bool(re.search(r"[Ѐ-ӿ]", text or ""))


def _detect_cyrillic_lang(*texts):
    joined = " ".join(t for t in texts if t).lower()
    if any(ch in _UK_ONLY for ch in joined):
        return "ukr"
    if any(ch in _RU_ONLY for ch in joined):
        return "rus"
    return None


def _spaced(text):
    """`text` with its whitespace collapsed, for the splitter's check (#602)."""
    return " ".join(text.split())


def _split_glued_translations(strings):
    """Split each glued Reverso translation string into its terms with Claude
    (#134) — multi-word phrases stay together. Any failure (no API key,
    offline, malformed reply) falls back to keeping the whole string as one
    term, so parsing never breaks."""
    strings = [s for s in dict.fromkeys(strings) if s]
    fallback = {s: [s] for s in strings}
    if not strings:
        return {}
    # No key, or paused (#663): the fallback without a call that could only
    # fail, or should not be made.
    if not billing.claude_available():
        return fallback
    try:
        import anthropic
        client = anthropic.Anthropic()
        numbered = "\n".join(f"{i}. {s}" for i, s in enumerate(strings))
        prompt = (
            "Below are lists of dictionary translations copied from Reverso. In "
            "each line the individual translation terms were concatenated "
            "without any separator. Split each line into its distinct "
            "translation terms. A term may itself be a multi-word phrase (e.g. "
            "'верховный правитель') — keep such phrases together. Do not "
            "invent, translate, reorder or drop anything; only insert the "
            "boundaries. Reply with ONLY a JSON object mapping each line number "
            '(as a string) to an array of terms, e.g. {"0": ["term1", '
            '"term2"]}.\n\n' + promptdata.rule("lines") + "\n\n"
            + promptdata.wrap("lines", numbered, block=True)
        )
        with applog.Timer() as timer:
            msg = client.messages.create(
                model=SPLIT_MODEL, max_tokens=2000,
                messages=[{"role": "user", "content": prompt}],
            )
        applog.model_usage(applog.USAGE_SPLIT, SPLIT_MODEL, msg, timer.ms)
        raw = "".join(b.text for b in msg.content if b.type == "text").strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
        data = json.loads(raw)
        result, rejected = dict(fallback), 0
        for k, v in data.items():
            terms = [t.strip() for t in v if isinstance(t, str) and t.strip()]
            if terms and 0 <= int(k) < len(strings):
                line = strings[int(k)]
                # Only boundaries may be inserted (#602): a term that is not
                # part of its own line was invented, or steered there by a
                # line written as an instruction, and must not reach a card.
                # Spacing is forgiven; the line then keeps its whole text.
                if all(_spaced(t) in _spaced(line) for t in terms):
                    result[line] = terms
                else:
                    rejected += 1
        applog.terms_split(len(strings), sum(len(t) for t in result.values()),
                           model=SPLIT_MODEL, rejected=rejected or None)
        return result
    except Exception as e:
        # The whole line is kept as one term; log why, since the fallback is
        # silent by design and the result looks like a parser bug (#30).
        applog.terms_split(len(strings), len(strings), model=SPLIT_MODEL,
                           error=e)
        return fallback


def _reverso_cards(entries, topic):
    """One card per word+POS, senses aggregated; glued translations AI-split."""
    # Only the colour-coded formats glue the terms together; plain text lists
    # them one per line, so those senses skip the AI split entirely (#137).
    splits = _split_glued_translations(
        [s["translations"] for e in entries for s in e["senses"]
         if s["translations"]]
    )
    cards = []
    for e in entries:
        pos_raw = e["pos_raw"].strip()
        # plain-text copy-pastes often carry no POS at all — leave it unset
        # rather than labelling the card "other" (#137)
        pos = REVERSO_POS_MAP.get(pos_raw.lower(), "other") if pos_raw else None
        expl, ex_en, ex_tr, terms, hints = [], [], [], [], []
        for s in e["senses"]:
            if s["explanation"]:
                expl.append(s["explanation"])
            if s["example"]:
                ex_en.append(s["example"])
            if s["ex_tr"]:
                ex_tr.append(s["ex_tr"])
                hints.append(s["ex_tr"])
            if s["translations"]:
                hints.append(s["translations"])
                for t in splits.get(s["translations"], [s["translations"]]):
                    if t not in terms:
                        terms.append(t)
            for t in s["terms"] or []:
                hints.append(t)
                if t not in terms:
                    terms.append(t)
        lang = _detect_cyrillic_lang(*hints) or "rus"
        card = {"word": e["word"], "pos": pos, "topic": topic}
        if expl:
            card["explanation_en"] = "; ".join(expl)
        if ex_en:
            card["examples_en"] = ex_en
        if terms:
            card[f"translation_{lang}"] = ", ".join(terms)
        if ex_tr:
            card[f"examples_{lang}"] = ex_tr
        cards.append(card)
    return cards


def parse_mht_file(data, topic=None):
    """
    Parse an .mht (MIME HTML, e.g. OneNote export) file and extract flashcard
    entries from lines shaped like 'word — explanation'.

    `data` is the raw file content as bytes. Returns a list of entry dicts.
    """
    return _entries_from_soup(_mht_soup(data), topic)


def _cards_from_lines(lines, topic):
    """
    Build the cards for one notes document, in document order.

    Reverso copy-pastes are parsed by the state machine (POS, senses,
    examples, translations); every line it does not claim is offered to the
    plain 'word — explanation' parser, so a file may mix both styles (#137).
    Words are de-duplicated, the richer Reverso card winning.
    """
    entries, consumed = _reverso_entries_from_lines(lines)
    cards = _reverso_cards(entries, topic)
    found = [(e["lines"][0], c) for e, c in zip(entries, cards)]
    seen_words = {c["word"].lower() for c in cards}
    for i, line in enumerate(lines):
        if i in consumed:
            continue
        entry = _entry_from_line(line["text"], topic)
        if entry and entry["word"].lower() not in seen_words:
            seen_words.add(entry["word"].lower())
            found.append((i, entry))
    found.sort(key=lambda pair: pair[0])
    return [card for _, card in found]


def parse_mht_preview(data, topic=None):
    """
    Like parse_mht_file, but also return the file's readable text so the UI can
    show the source alongside the parsed cards for review before saving.

    Reverso dictionary copy-pastes (issue #134) are parsed with the richer
    Reverso parser (POS, senses, examples, AI-split translations); anything
    else falls back to the 'word — explanation' line parser.

    Returns (entries, source_text).
    """
    soup = _mht_soup(data)
    return _cards_from_lines(_reverso_lines_from_soup(soup), topic), _readable_text(soup)


# --- .txt and .docx notes (issue #137) --------------------------------------
# Same two styles as .mht, in formats that carry less structure:
#   .docx keeps Reverso's colours in the run properties, so it reuses the
#         colour classifier;
#   .txt  has no formatting at all, so its lines are classified by shape
#         (see _reverso_lines_from_text).

TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "cp1251", "latin-1")
SENSE_RE = re.compile(r"^(\d+)[.)]\s*(.*)$")
DOCX_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _decode_text(data):
    """Decode uploaded note bytes; latin-1 accepts anything, so it can't fail."""
    if isinstance(data, str):
        return data
    for encoding in TEXT_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", "replace")


def _trailing_pos(text):
    """The Cyrillic part-of-speech word a Reverso header ends with, if any."""
    parts = text.rsplit(" ", 1)
    if len(parts) == 2 and parts[1].lower() in REVERSO_POS_MAP:
        return parts[1]
    return None


def _reverso_lines_from_text(texts):
    """
    Classify plain-text lines, which carry no colours, by their shape.

    A Reverso block copied as text looks like:

        lucid dream                                  <- header
        1. (awareness) dream where you know …        <- sense + explanation
        In a lucid dream, she flew over mountains.   <- English example
        Во вещем сне она летала над горами.          <- its translation
        вещий сон                                    <- translation terms,
        осознанный сон                                  one per line

    A header is a line ending in a Cyrillic part-of-speech name ("fount
    Существительное"), or the line directly above a "1." sense marker. A blank
    line ends the block, so ordinary 'word — translation' notes around it are
    left to the line parser.
    """
    texts = [" ".join((t or "").split()) for t in texts]
    headers = {}
    for i, text in enumerate(texts):
        if not text:
            continue
        pos = _trailing_pos(text)
        if pos:
            word = text[: -len(pos)].strip()
            if word:
                headers[i] = (word, pos)
        elif (i and texts[i - 1] and (i - 1) not in headers
                and not SENSE_RE.match(texts[i - 1])):
            # "1." opens a block, so the line right above it is the header
            # (later senses continue the block and must not restart it)
            match = SENSE_RE.match(text)
            if match and match.group(1) == "1":
                headers[i - 1] = (texts[i - 1], "")

    lines = []
    inside = sense_open = example_seen = ex_tr_seen = False
    for i, text in enumerate(texts):
        line = {"text": text, "header": None, "sense": False,
                "field": None, "terms": None}
        lines.append(line)
        if not text:
            inside = False          # a blank line closes the block
            continue
        if i in headers:
            line["header"] = headers[i]
            inside, sense_open = True, False
            continue
        if not inside:
            continue
        match = SENSE_RE.match(text)
        if match:
            line["sense"] = True
            sense_open, example_seen, ex_tr_seen = True, False, False
            if match.group(2):      # "1. (context) explanation" on one line
                line["text"] = match.group(2)
                line["field"] = "explanation"
            continue
        if not sense_open:          # single-sense block: no "N." marker
            line["sense"] = True
            line["field"] = "explanation"
            sense_open = True
            continue
        if not _has_cyrillic(text):
            if not example_seen:
                line["field"] = "example"
                example_seen = True
        elif example_seen and not ex_tr_seen:
            line["field"] = "ex_tr"
            ex_tr_seen = True
        else:
            line["field"] = "translations"
            line["terms"] = [text]
    return lines


def _docx_paragraphs(data):
    """
    [(text, [(run_text, colour), …])] for every paragraph of a .docx, in
    document order (table cells included — a cell simply wraps paragraphs).

    Read with the standard library rather than python-docx: the app would
    otherwise gain a runtime dependency just to reach the run colours (#137).
    """
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        xml = archive.read("word/document.xml")
    paragraphs = []
    for node in ET.fromstring(xml).iter(DOCX_NS + "p"):
        runs = []
        for run in node.iter(DOCX_NS + "r"):
            text = "".join(t.text or "" for t in run.iter(DOCX_NS + "t"))
            if not text:
                continue
            colour = ""
            properties = run.find(DOCX_NS + "rPr")
            if properties is not None:
                element = properties.find(DOCX_NS + "color")
                value = (element.get(DOCX_NS + "val") or "") if element is not None else ""
                if value and value.lower() != "auto":
                    colour = "#" + value.upper()
            runs.append((text, colour))
        paragraphs.append(("".join(text for text, _ in runs), runs))
    return paragraphs


def _reverso_lines_from_docx(paragraphs):
    """Classify .docx paragraphs by the Reverso colour palette, exactly as the
    .mht path does — Word keeps the colours in the runs' properties."""
    lines = []
    for text, runs in paragraphs:
        text = " ".join(text.split())
        header = None
        pos = next((" ".join(t.split()) for t, colour in runs
                    if colour == REVERSO_POS_COLOUR), None)
        if pos and pos in text:
            word = text[: text.rfind(pos)].strip()
            if word:
                header = (word, pos)
        # a paragraph's colour is the one covering most of its text
        coloured = {}
        for run_text, colour in runs:
            if colour:
                coloured[colour] = coloured.get(colour, 0) + len(run_text)
        colour = max(coloured, key=coloured.get) if coloured else ""
        marker = bool(re.match(r"^\d+\.$", text))
        lines.append({
            "text": text,
            "header": header,
            "sense": marker,
            # Word colours the "N." markers like examples — they hold no text
            "field": None if marker else REVERSO_LINE_COLOURS.get(colour),
        })
    return lines


def parse_txt_preview(data, topic=None):
    """Parse a plain-text notes file. Returns (entries, source_text)."""
    text = _decode_text(data)
    lines = _reverso_lines_from_text(text.splitlines())
    return _cards_from_lines(lines, topic), text.strip()


def parse_docx_preview(data, topic=None):
    """Parse a Word (.docx) notes file. Returns (entries, source_text)."""
    paragraphs = _docx_paragraphs(data)
    lines = _reverso_lines_from_docx(paragraphs)
    source = "\n".join(line["text"] for line in lines if line["text"])
    return _cards_from_lines(lines, topic), source


NOTES_PARSERS = {
    ".mht": parse_mht_preview,
    ".mhtml": parse_mht_preview,
    ".txt": parse_txt_preview,
    ".docx": parse_docx_preview,
}


def parse_notes_preview(filename, data, topic=None):
    """
    Parse an uploaded notes file, choosing the parser by extension (#137).

    Raises ValueError for anything but .mht/.mhtml/.txt/.docx.
    Returns (entries, source_text).
    """
    extension = os.path.splitext(filename or "")[1].lower()
    parser = NOTES_PARSERS.get(extension)
    if parser is None:
        raise LearnerError(f"Unsupported notes format: {extension or filename}")
    try:
        return parser(data, topic=topic)
    except LearnerError:
        raise
    except (zipfile.BadZipFile, ET.ParseError, UnicodeDecodeError) as error:
        # A damaged or mislabelled file (#664). Its own text -- "File is not a
        # zip file" -- is the library's, and "please try again" would be wrong:
        # the same file fails the same way.
        raise LearnerError(
            f"That file could not be read as {extension}. Please check it "
            "opens, save it again and upload the new copy.") from error
