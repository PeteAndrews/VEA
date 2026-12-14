# Study data handling (pilot)

## What is stored

Pseudonymous participant IDs, assignments, study progress, questionnaire answers (participants are asked not to enter identifying details), trial marks, marking judgements, AI interpretations, conversations, and optional interaction events when recording is enabled.

## Where

- **Pilot production:** UK-region Azure PostgreSQL (planned in Stage 5); connection strings and API keys only in App Service settings.
- **Local development:** PostgreSQL on the developer machine (`VEA_DATABASE_URL`).

## Access

- **`vea_app`:** DML only at runtime (no DDL on the app connection).
- **`vea_admin`:** Migrations and maintenance from an allow-listed machine or controlled console session.
- **Researchers:** Exports via local CLI (`export-study`, Stage 5), not over HTTP.

## Retention and deletion

Retention follows the study protocol. To delete one participant’s rows on request, remove or anonymise records keyed by `participant_id` across study, marking, and questionnaire tables in a single maintenance transaction (script to be maintained with Stage 5 exports).

## Tokens

Plaintext login tokens are **not** in git. They live in gitignored `config/studies/*-tokens.json` and are stored in Postgres as digests only. Rotate tokens if older values were ever committed to history.