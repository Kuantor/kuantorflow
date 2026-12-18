# KuantorFlow — Development Report

**Period:** 29 October – 18 December 2026 · **Repositories:** [kuantorflow](https://github.com/Kuantor/kuantorflow) · [ai_agent](https://github.com/Kuantor/ai_agent) · [kuantorflow_automation](https://github.com/Kuantor/kuantorflow_automation)

---

## Executive Summary

**Development was paused from 29 October to 12 December, and resumed for one week.** Nothing merged during the pause.

The week of 13–18 December did three things:

- **Paid features are easier to control.** The site's Anthropic API key was replaced. A failed AI call now shows the learner a sentence rather than the API's raw error. One setting pauses every paid feature at once, with a banner on every page. The key lives in a single file.
- **Mykola costs about 63% less.** He moved from Claude Opus 5 to Claude Sonnet 5.5, which was measured before the switch and checked live after it.
- **The three READMEs describe the project as it is now.**

All of it is deployed and was checked on PythonAnywhere.

| Repository | Merged PRs |
|---|---|
| kuantorflow | 6 |
| kuantorflow_automation | 6 |
| ai_agent | 3 |
| **Total** | **15** |

**Five issues were closed, all completed:** four in kuantorflow and [ai_agent#99](https://github.com/Kuantor/ai_agent/issues/99). **Ten tickets were filed**, nine in kuantorflow and one in ai_agent. Four of them were closed within the period.

The test suite grew from **3,278 to 3,338** offline tests, and from 3,497 to **3,550** with the real-MySQL tier included. Both tiers pass. Three tests skip in the full run, as before. The seven live tests, which only check the public site, were not run this time.

*All 33 commits across the three repositories were authored by Kuantor. The 15 recorded under the full name Anton Kuznietsov are pull requests merged through GitHub's web page, from the same address. The other 18 all carry a `Co-Authored-By: Claude` trailer. No GitHub Copilot commits were found in any repository.*

---

## Completed Work by Theme

### 1. Paid features: one key, one switch, readable failures

The Anthropic API key was replaced in mid-December. There is now one key per place: one on PythonAnywhere, a separate one for local development. The work around it makes the paid features simpler to operate.

- **[#664](https://github.com/Kuantor/kuantorflow/issues/664) ([#665](https://github.com/Kuantor/kuantorflow/pull/665)): a failed AI call shows a sentence, never the raw error.**
  - Until now a rejected key or an exhausted balance reached the learner as the API's own message, in English, with a request id.
  - Now every paid path answers with a short sentence in the site's voice and logs the reason. A word lookup still saves its dictionary half.
  - An empty `ANTHROPIC_API_KEY=` line counts as no key.
- **[#663](https://github.com/Kuantor/kuantorflow/issues/663) ([#666](https://github.com/Kuantor/kuantorflow/pull/666)): `PAID_PAUSED=1` pauses every paid feature.**
  - One line in `.env` and a Reload turn off the AI features: Mykola, the generated texts and topics, the translations, the Quiz's meaning check. A banner on every page says so.
  - Every path asks `billing.claude_available()`, so there is one place to look. The free parts of the site keep working.
  - Before that, removing the key was the only switch, and it left half-working panels behind.
- **[#667](https://github.com/Kuantor/kuantorflow/issues/667) ([#668](https://github.com/Kuantor/kuantorflow/pull/668), [ai_agent#100](https://github.com/Kuantor/ai_agent/pull/100)): the key lives in `kuantorflow/.env` only.**
  - Mykola runs inside the app and reads the same environment, so the copy in `ai_agent/.env` was never read.
  - Removing it leaves one file to protect and one file to change on a rotation.
- **Verified on production** ([kuantorflow_automation#251](https://github.com/Kuantor/kuantorflow_automation/pull/251)). A verification report records ten checks on PythonAnywhere, all passed:
  - the banner and the hidden panels;
  - a paused chat answering 503 with a `PAUSED` log line;
  - no translation call while paused;
  - usage counters unchanged;
  - the new key's first calls.

### 2. Mykola on Claude Sonnet 5.5

**[ai_agent#99](https://github.com/Kuantor/ai_agent/issues/99) ([ai_agent#101](https://github.com/Kuantor/ai_agent/pull/101), [#669](https://github.com/Kuantor/kuantorflow/pull/669)).**

The cost was measured from `mykola.log` before anything changed. On Opus 5 a conversation's first message cost about 3.75 ¢ and a short follow-up about 0.9 ¢. A generated text costs 0.16 ¢.

The move needed three changes beyond the model name, because Sonnet 5.5 rejects or reinterprets what Opus accepted:

- the recap turns thinking off with `between_tools`, since `disabled` is now an error;
- effort is always sent: `medium` for a normal turn, `low` for fast thinking, since the levels are recalibrated;
- the tool rounds send each answer's thinking blocks back unchanged, which two new checks pin.

Mykola's usage line now names its model. The cost report therefore prices a week that spans the switch correctly.

The live check was one pass of seven steps as one conversation, for **$0.069 across ten calls**:

- a greeting;
- say/tell explained in Ukrainian;
- a card saved;
- a quiz;
- an off-topic question;
- "are you ChatGPT?";
- a recap.

The same tokens at Opus 5's prices would cost about $0.19. **Deployed on 18 December.** Production's first Sonnet line wrote `model=claude-sonnet-5-5`, and Mykola answers that he is Claude Sonnet 5.5.

### 3. The READMEs describe the project as it is

- **[#661](https://github.com/Kuantor/kuantorflow/issues/661) ([#662](https://github.com/Kuantor/kuantorflow/pull/662)):** kuantorflow's README is now a short front door: what the site is, how to run it, where the rest lives. The design log it had grown into moved to `docs/dev`.
- **[kuantorflow_automation#248](https://github.com/Kuantor/kuantorflow_automation/pull/248):** the test repository's README describes the whole repository and the three test tiers.
- **[ai_agent#98](https://github.com/Kuantor/ai_agent/pull/98):** ai_agent's README describes it as Mykola's engine rather than an early prototype.
- **[#658](https://github.com/Kuantor/kuantorflow/pull/658):** `CLAUDE.md` gives the full offline suite as about 3,500 tests, not 2,700.

### 4. Tickets filed

- **[#654](https://github.com/Kuantor/kuantorflow/issues/654): Mykola in Telegram**, answering like the widget and under the same limits. Now at the top of *Highest Prio*, and the main reason the cost of a "first" message mattered.
- **Duplicate cards and privacy:**
  - [#659](https://github.com/Kuantor/kuantorflow/issues/659): a private card should not stop other learners from saving the same word;
  - [#660](https://github.com/Kuantor/kuantorflow/issues/660): Mykola should not name another learner's private topic when a save is a duplicate;
  - [#655](https://github.com/Kuantor/kuantorflow/issues/655): a unique key on `(word, pos)`, to make the duplicate rule airtight.
- **[#657](https://github.com/Kuantor/kuantorflow/issues/657):** run the test suite on every pull request with GitHub Actions.
- **[#656](https://github.com/Kuantor/kuantorflow/issues/656):** an interview deck, with question cards holding your own answers, on the SM-2 schedule.

---

## Production

Read with `scripts/weekly_numbers.py` on PythonAnywhere on 18 December, for the whole window from 28 October. **Over seven weeks of pause, production stayed quiet and healthy.**

- **953 requests** in 51 days:
  - 785 answered 200 and 107 answered 206;
  - 52 answered **404**: 25 crawler requests for sitemap files, 7 for a favicon, and the rest for configuration and API paths that do not exist;
  - the single **503** was the deliberate paused-chat check on 17 December;
  - 861 requests were anonymous and 92 signed in.
- **Crawlers:** 162 requests for `robots.txt`, which keeps the deck out of search results (#458).
- **The home page:** median **759 ms** against 754 ms last edition, p95 3.1 s. The slowest pages took 6.0–7.5 s with 10–11 database connections, which is what [#554](https://github.com/Kuantor/kuantorflow/issues/554) is for. The single slowest, 9.3 s on 14 November, opened only two connections, so it was not the database.
- **AI usage was small:**
  - Haiku: six translations and one generated text.
  - Mykola: two calls during the pause, then eight on Opus and one on Sonnet in the last two days. On 18 December, 15,228 tokens came from the prompt cache.
- **Visits:**
  - About thirty anonymous visitors between 4 and 14 November, one or two pages each.
  - Otherwise our own account, on the days work happened.
  - **2 accounts in all, none new.**
- **No admin emails were attempted, and the alphabet check dropped nothing.**

---

## Technical Highlights

**A switch beats a removal.** Taking the key out was the only off switch, and it left panels that half-worked. A named setting that every path asks gives one clean state, and a banner that tells the visitor why.

**One copy of a secret.** The second key file was never read, so it added a place to protect without adding any function. Removing it is a security change with no code in it.

**Price it before changing it.** The case for Sonnet came from Mykola's own usage lines, not from a price table. The live check after the move was budgeted as one pass, as one conversation, so the prompt was cached once.

**A cache is evidence.** After the deploy, three usage lines read the same cache entry. A cache belongs to one model, so the site had not restarted with the new code, even though the code on disk was new.

---

## Lessons Learned

1. **A new test can pass without testing anything.** `tools/prove_fails.py` found two of #663's tests vacuous. One stubbed a call whose exception the code swallows anyway. The other never reached the model, because the test had no past chats to recap. Both were rewritten, and all sixteen breaks were then caught.

2. **`git pull` does not change a running site.** The pull put the new Mykola on disk, but production answered on Opus for ten more minutes. `touch` on the WSGI file restarted it, as Reload should.

3. **A rule written in the docs is still a rule to test.** The runbook's old two-file instruction was pinned by two tests. When the rule changed they had to change with it, and each was proved against the new wording.

4. **A model upgrade is an API change.** Sonnet 5.5 rejects `disabled` thinking and recalibrates effort. Pinning the request's shape, not the reply's wording, is what caught both before deploy.

---

## Plans

Development resumes. Every merged change is live on PythonAnywhere, and no branch is open.

### Next

| | |
|---|---|
| ai_agent#99 follow-up | A week of Sonnet numbers from `weekly_numbers.py`; only then decide whether the chat ceilings, sized for Opus, can loosen |
| kuantorflow#654 | Mykola in Telegram, now at the top of *Highest Prio* |
| kuantorflow#659, #660 | A private card's duplicate rule: what other learners can save, and what Mykola may name |

### Still open from before the pause

| | |
|---|---|
| kuantorflow#647 | CSRF protection, and `/logout` off `GET` |
| kuantorflow#620 | Say in the guide which parts an AI writes, and that they can be wrong |
| kuantorflow#648 | JSON requests get Flask's HTML error page |
| Tasks tab | Schedule the daily report (#593), so the admin emails start |
| Backups | Keep one copy outside the PythonAnywhere account |

### Highest Prio

| | |
|---|---|
| kuantorflow#654 | Mykola in Telegram (new) |
| kuantorflow#144 | Fill the missing translation on cards parsed from notes |
| kuantorflow#185, #194 | Images for words and topics, and the copyright question they share |
| kuantorflow#216 | Descriptions for topic sections |
| kuantorflow#233 | Word games umbrella: **complete; should close** |
| ai_agent#19, #61 | Extend card meanings; message times in the chat |

### Not on the board

| | |
|---|---|
| ai_agent#87, #89, #91–#93 | The five open Mykola hardening tickets, for a fifth edition. #93, an evaluation suite against the real model, would have replaced this period's hand check |
| kuantorflow_automation#173 | The live smoke check still needs a kuantorflow checkout |

Every kuantorflow ticket filed in this period is on the board.

### Board housekeeping

- ***In Progress*** still holds [#227](https://github.com/Kuantor/kuantorflow/issues/227) and [#396](https://github.com/Kuantor/kuantorflow/issues/396), both closed, for a seventh edition. [#110](https://github.com/Kuantor/kuantorflow/issues/110) is there too and is part of #632.
- **Finished umbrellas:** [#233](https://github.com/Kuantor/kuantorflow/issues/233) and [#265](https://github.com/Kuantor/kuantorflow/issues/265) should close.
- **Superseded:** [#22](https://github.com/Kuantor/kuantorflow/issues/22) is replaced by #507.

---

*Report generated 18 December 2026 from GitHub pull-request, issue, project-board and commit data across the three repositories, and from production's numbers read on PythonAnywhere on 18 December with `scripts/weekly_numbers.py`, following the process recorded in `reports/README.md` (#252). Merged-PR window: 13 December 2026 (kuantorflow#658) through 18 December 2026 (kuantorflow#669), excluding the previous edition's own pull request (#653); kuantorflow_automation#248 through #253; ai_agent#98 through #101.*
