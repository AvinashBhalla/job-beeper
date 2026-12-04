# Resume tailoring: implementation plan

## Dev milestone 1: private career evidence

The first dev slice creates a user-owned evidence library from resume and LinkedIn uploads.

- PDF/DOCX and LinkedIn ZIP files are parsed in memory and discarded.
- The deterministic parsers return bounded snippets and source labels. The user can uncheck any item before saving.
- Saving requires an explicit consent checkbox. Evidence is written to `candidate_career_evidence`, keyed by the authenticated user ID.
- Evidence payloads are encrypted with Fernet using `JOB_RADAR_CAREER_EVIDENCE_ENCRYPTION_KEY`; the key is held in the dev/prod secret store, never in Git. Keep a protected backup of each environment's key because evidence cannot be decrypted if that key is lost. Dev deployment reads it from `/home/ubuntu/.config/job-beeper/dev-career-evidence.env`.
- The Resume page can list or delete the current account's evidence. The API never accepts a user ID from the browser for these operations.
- Resume content is not sent to hosted LLM providers. The first slice has no AI dependency or paid model API.

This milestone does not yet generate a tailored document. It establishes the evidence and consent model needed before generated claims can be tied back to user-provided sources.

## Next milestones

1. **Evidence review and gaps:** parse a job description, compare required skills with confirmed evidence, and ask concise questions only for important gaps. Answers and metrics are separate user-provided evidence; they are never treated as verified until the user confirms them.
2. **Tailored resume draft:** select only relevant confirmed evidence, retain provenance for every claim, and produce an editable DOCX plus PDF. Add deterministic checks for unsupported claims, dates, metrics, and layout.
3. **Templates and iteration:** let users select a template, review the result, request edits, and download the final source and document. Keep the exact application URL available in the same flow.

The encryption key must be generated once per environment and retained unchanged. If it is missing, evidence saves fail closed. Do not copy a dev key into production or rotate a key without an explicit migration that re-encrypts existing rows.

## Model and skill choice

A reusable skill should contain general workflow rules, schemas, and validation requirements. A user's manual and evidence remain private, account-scoped data; they must not be embedded in the shared skill, prompts, or repository.

An SDK is a client library and does not provide a model by itself. An agent framework such as ADK is unnecessary for the initial linear workflow. If local language-model help is needed, use an explicitly configured Ollama instance through a local-only adapter with structured JSON output, source-quote validation, a short timeout, and no hosted-provider fallback. Keep deterministic extraction and document validation usable when Ollama is unavailable. Benchmark the model and hardware before setting a latency target; five to six seconds is not guaranteed by the current code.

## Source references

- The personalized master manual is user data, not product code. It must be imported into that user's evidence/profile only with their consent.
- `resume_preflight_updated.py` is a personal LaTeX validator. Do not execute it as part of service requests or use its personal rules as defaults for other users. A future template validator should be a reviewed, general-purpose implementation with tests and no personal facts.
