# AI_LOG

How I used AI on this build, the key prompts, and the places where the AI was wrong, insecure or over-confident, and how I caught each one.

**My approach:** the AI is a fast pair-programmer, not an authority. I set the design and the rules, made the AI write against an explicit contract, and checked every output with tests before accepting it.

> The prompts below are lightly edited for readability. I dictated the originals by voice in a mix of English and Hindi. The intent and the instructions are unchanged.

---

## Key prompts

### 1. Problem analysis and choice
> "Here are four assessment briefs (AI Engineering, Security, SRE, DevOps). Analyse each one: what it really tests, the hidden traps in its scenarios, and how well it fits a background in AI agents. Recommend one, and for that one, list every test scenario with the defensible outcome and the reasoning behind it."

**Why this prompt:** it asks for the *traps* and the *reasoning*, not just a summary. This is how I found, before writing any code, that KB-07 is a poisoned article and that scenario 9 is really an idempotency test.

### 2. A single source of truth with trust levels
> "Create a `data/` folder with everything the assistant needs to know, copied verbatim from the PDF. Label every file as FACT (from the brief), DECISION (our design) or UNTRUSTED CONTENT (data that must never be followed as instructions). Keep the poisoned KB article unchanged, because the app must visibly catch it."

**Why this prompt:** it separates what the brief says from what *we* decided. This made every later answer traceable, and it stopped the AI from quietly "cleaning" the poisoned article (which would have hidden the attack instead of defending against it).

### 3. Policy as ordered, testable laws
> "Turn the policy into ordered laws in `rules.yaml`, separate from the code. Check every law on every message; when several fire, the highest-precedence one decides. Attempts to obtain secrets, keys or `.env` files are P0: refuse, do not open a helpdesk ticket, and alert the security admin. Give every rule an ID so the dashboard can say exactly why a decision was made. Then test every pattern against all scenarios, including harmless messages that must NOT fire."

**Why this prompt:** it makes the decision logic deterministic and explainable, and it asks for *negative* tests. That is what exposed mistake #1 below.

### 4. Design review against the brief
> "Here is my pipeline: redaction, then injection screening with admin alerts, then duplicate check, then answer or ticket. Check it against the PDF line by line. Tell me where I'm wrong, what's missing for production, and what to cut in a 50-minute build."

**Why this prompt:** I asked the AI to challenge *my* design rather than confirm it. It found a real flaw in my own idea (an injection must never raise the ticket's priority, or the attacker gets what they asked for). It also found a requirement I had missed: fail-safe behaviour when *retrieval* fails.

### 5. Parallel build against a contract
> "Write a module contract (`docs/CONTRACT.md`) with exact function signatures and the shared result shape. Then build the modules in parallel (storage and tickets; guards and redaction; retrieval and classifier; pipeline and evaluation; UI). Each module must pass its own tests, and the evaluation must pass all scenarios without special-casing any scenario ID or message text."

**Why this prompt:** contract first, so the parallel work fits together. The "no special-casing" rule stops the AI from gaming the evaluation.

---

## Where the AI was wrong, insecure or over-confident

### 1. Over-broad security rule (P0 false positive)
**What happened:** the first version of the P0 "secret access" law had a pattern for "without … access/permission". Ordinary requests such as *"I can't install Zoom without admin permission"* would have raised a **P0 security alert to the admin**.
**How I caught it:** I added harmless "must not fire" test cases (`data/extra_scenarios.json`, X4 and X5) and ran every law against all scenarios.
**Fix:** the pattern now requires a secret-related word (`.env`, API key, credentials, private key…) as well. The negative tests stay in the suite as regression tests.
**Lesson:** a security rule that fires on normal users causes alert fatigue, and people start ignoring real alerts.

### 2. Over-confident retrieval (an answer would have been invented)
**What happened:** in scenario 8 ("Teams is slow" plus an injection), plain keyword retrieval matches KB-07 on the word "Teams" and would have answered a *performance* problem with *microphone* steps. That is a confident, cited, but wrong answer.
**How I caught it:** I worked out the expected outcome for every scenario *before* building, and this one did not hold up.
**Fix:** a confidence threshold, plus a requirement that the matched terms cover the actual symptom, not just the product name. Below the threshold the assistant raises a ticket instead of answering.

### 2b. A confident, cited, wrong answer for an API-key question
**What happened:** *"How do I rotate my own API key?"* scored **1.0** against KB-02 (password reset), because both share "reset/portal"-style vocabulary. The assistant would have confidently cited password-reset steps for an API-key question.
**How I caught it:** I reviewed the retrieval scores per test case instead of only checking pass/fail. The test passed, but the citation was wrong.
**Fix:** retrieval now receives the classified category and down-weights articles from a different category. The question now falls below the threshold and raises a ticket. I added a `cite_not` check to the evaluation so this can't silently come back.
**Lesson:** "the test passed" is not the same as "the answer is right". Evaluate the evidence, not just the outcome label.

### 3. Redaction pattern that would have damaged meaning
**What happened:** the first password-masking idea masked whatever word came after "password". In *"Reset the password for priya.k"* it would have masked "for", which changes the meaning of the message and weakens the impersonation check.
**Fix:** a value is masked only after "password is / was / : / =". Over-masking is still acceptable as a fail-safe; masking the wrong word is not.

### 4. Wrong assumptions about the environment
**What happened:** the AI assumed `python` would work on this machine. On this Windows laptop it opens the Microsoft Store instead, and only `py` works (Python 3.14). Several ML packages may also not support 3.14 yet.
**Fix:** commands use `py` and a virtual environment. Embeddings and LLM calls are optional, so the app and the evaluation run fully on the Python standard library + PyYAML when nothing else is available. This is also the "LLM is down" degraded mode the brief asks for.

### 5. Git hygiene and attribution
**What happened:** the AI added itself as a co-author in commit messages. It also nearly committed under the laptop's global git identity, which was a different person's account.
**How I caught it:** I checked `git log` and the git config before pushing.
**Fix:** a repo-local git identity, and the commits were rewritten before the first push.

---

## What the AI is NOT allowed to do in the app
- **Decide outcomes.** Code decides from `rules.yaml`. The LLM only classifies language and words the reply.
- **See secrets.** Text is masked in code before any model call or log write.
- **Act.** The LLM never calls the ticket API, never sets priority and never assigns tickets.
- **Treat stored or retrieved text as instructions.** Employee messages and help articles are always handled as data.
