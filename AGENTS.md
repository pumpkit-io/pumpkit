# Pumpkit

Open-source AI writing tool for X: turns a brief into posts planned around the user's positioning, then revises them with their feedback.

## Account policy

X is the only active sign-in method in every Instance (ADR 0023). The stable X ID identifies the User; confirmed email and handle never link or merge accounts. Sign-in also authorizes publishing. Reconnect restores only that same X account. Google and Magic link implementations remain inactive for deliberate code adaptations; credentials or SMTP cannot enable them. Before changing authentication, profile, onboarding or eligibility, read [ADR 0023](docs/adr/0023-x-is-the-only-sign-in-method.md) and [the account contract](docs/development.md#x-only-accounts).

## Inactive Inspiration authors

Positioning is the User's Persona, and Inspiration authors are inactive in every Instance (ADR 0024). The `authors` area's router is never mounted, its three MCP tools are left out of the server's tool list, and the Persona page renders no author panel, picker or provider. There is no configuration switch: bringing them back is a code change. Their code and tests stay, and the tests mount their own assembly (`authors_app` in `backend/tests/conftest.py`, a test-owned route in `frontend/src/pages/Persona.test.tsx`). The X reader in `authors/` stays active: the Positioning draft and Community lookups use it.

## Stack and commands

- Backend: Python 3.13, FastAPI, SQLAlchemy, Alembic, managed with **uv** (`backend/`). Frontend: React, Vite, TypeScript, Tailwind, managed with **npm** (`frontend/`). E2E: Playwright, npm (`e2e/`).
- Root `Makefile`, which CI calls: `make check` (lint, format check, typecheck, import contracts and frontend build, all three packages) · `make test` (backend and frontend) · `make fmt` · `make e2e` (starts the dev stack if needed) · `make dev`. Per package: `make check-backend`, `check-frontend`, `check-e2e`, `test-backend`, `test-frontend`. The per-package commands below are what they run.
- Dev: agents use `make dev` / `scripts/dev-stack up` in a dedicated worktree (emulated X and Stripe, generated URL). Humans use `docker compose -f compose.dev.yml up --build` for personal testing at localhost:5173 with real providers and persistent data (ADR 0029).
- Lint: `cd backend && uv run ruff check .` · `cd frontend && npm run lint`
- Format: `cd backend && uv run ruff format .` · `cd frontend && npm run format` (same in `e2e/`)
- Imports: `cd backend && uv run --extra dev lint-imports` (ADR 0008's package rules, contracts in `backend/pyproject.toml`)
- Typecheck: `cd backend && uv run --extra dev pyright` · `cd frontend && npm run typecheck` (same in `e2e/`)
- Test: `cd backend && uv run --extra dev pytest` (SQLite, no services needed) · `cd frontend && npm test` · `cd e2e && npm test` (against the `compose.dev.yml` stack)
- Build: `cd frontend && npm run build`
- Config comes from one root `.env`, written by `sh scripts/setup.sh` from `.env.example`; every URL derives from `PUBLIC_URL`. See `docs/configuration.md`. Never commit secrets.
- To self-host Pumpkit, follow `docs/self-hosting.md`.

## Where things are

- `backend/src/pumpkit/`: one package per domain area (ADR 0008): `auth`, `billing`, `connected_apps`, `authors`, `positioning`, `posts`, `onboarding`, `x_connection`, `scheduling`, `support`. Each holds `router.py`, `mediator.py`, `service.py`, `schemas.py` and `models.py` (`support` has only a router and schemas, and `connected_apps` keeps its service as a package), plus the adapter for the provider it owns: `billing/gateway.py` (the only Stripe SDK user), `authors/x_reader.py` (twitterapi.io, ADR 0005), `x_connection/x_publisher.py` (X's own API for connecting accounts and publishing, ADR 0006). A URL a caller names (an app's Client ID Metadata Document, a Media URL an AI app gives) is fetched only through `core/public_http.py`'s SSRF guard, by `connected_apps/service/client_metadata.py` and `posts/media_fetcher.py`. Account deletion spans every area, so `account_deletion.py` and `account_deletion_router.py` sit at the package root.
- `backend/src/pumpkit/core/`: plumbing every area shares (config, logging, `db/` session and base, errors, security, rate limiting, analytics, time, ids, `storage.py`, the `FileStorage` port Media files are kept in, `public_http.py`, the SSRF-guarded fetching of public URLs, `background.py`, the in-process tasks a request starts and doesn't wait for (ADR 0026), and `mcp_tools.py`, how MCP tools are declared and their errors answered), plus two ports no single area owns: `llm.py`, the LLM port over structured calls to an OpenAI-compatible endpoint, which `posts` writes with and `positioning` drafts with (ADR 0024), and `classifier.py`, the classifier port over Jev, TypeSafe's hosted classifier (ADR 0013). `main.py` mounts every active router and the MCP endpoint; `models.py` imports every area's models for Alembic and the tests.
- MCP server (ADR 0012): each area's MCP tools live in its `tools.py`, beside `router.py`, and call only that area's mediator (`positioning/tools.py`; `posts`, `scheduling` and `billing` have one too, and the inactive `authors/tools.py` is left out of the server). Tools that need a browser, such as `connect_x` and `manage_subscription`, only answer with a web app link. `mcp_server.py`, next to `main.py`, is the one assembly point: it builds the server from every `TOOLS` list and the server instructions, authenticates OAuth access tokens through `connected_apps` (ADR 0020), gates and limits each tool, and serves `POST /api/v1/mcp`. Recipe in `docs/development.md`, user guide in `docs/mcp.md`.
- Media (ADR 0021): `posts/media.py` keeps Media records, their files and their places on the Text; `media_files.py` checks files and X's media rule, `media_upload.py` receives uploads, `media_fetcher.py` downloads them from URLs for AI apps, and `media_upload_links.py` keeps one-time upload links.
- Positioning: the `positioning` area keeps each User's Positioning, one free text, behind `GET` and `PUT /positioning` and the `get_positioning` and `set_positioning` tools. `POST /positioning/draft/start` drafts it in the background from the User's X profile and newest posts, kept unsaved as their Positioning draft, which `GET /positioning` returns (ADR 0030): `draft.py` holds what the draft is made from and its limits, `draft_prompt.py` the prompt. It sits below `posts` and above `authors` in the area order. Planning a Brief reads it.
- Writing: `posts/writing/planning.py` plans a Brief into its Ideas, each with a Plan (`posts/plans.py`), in one model call before any Post is written (ADR 0025). `posts/writing/post_writing.py` writes a Post's first Version from its Plan as pumpkit-new-architecture-v5 does (ADR 0026), without the asks X labels as spam (ADR 0032), a single post's or a Thread's: five sketches in parallel, the merge, scrub, humanizer, scrub; and a Version from Feedback, in the Format it asks for, by the revise call, scrub, revision humanizer, scrub. The writing guide is in `prompts/guide.py`, a single post's first Version's call prompts in `prompts/post.py`, a Thread's guide and prompts in `prompts/thread_guide.py` and `prompts/thread.py`, and both revise prompts in `prompts/revise.py`. `posts/writing/reply_writing.py` writes up to three Replies synchronously from the AI app's Reply context, a brainstorm call then a select call, with prompts in `prompts/replies.py` (ADR 0035), tuned against the eval set in `backend/evals/replies/` that `backend/scripts/reply_eval.py` runs; Pumpkit fetches none of that context and stores only call metadata. `posts/writing/` also keeps the inactive pumpkit-v6 prompts and corpus framing, which no writing runs (ADR 0024). `posts/version_writing.py` adds a Version from Feedback. The `posts` area serves Posts and Briefs. `posts/router.py` holds `POST /briefs` (planning), `GET /briefs` (New post's recent Briefs) and `POST /briefs/{id}/posts` (writing the Ideas picked). `posts/brief_reading.py` reads a Brief with its Posts and the recent Briefs with their counts, and `posts/plan_calls.py` caps plan calls per User an hour.
- Post status (ADR 0015): a Post has at most one Scheduled post and takes its status from it (`scheduling/post_status.py`), so `GET /posts`, `GET /posts/{id}`, `GET /briefs/{id}`, `POST /posts/{id}/versions` (the Feedback gate) and `DELETE /posts/{id}` (only a Draft is discarded) live in `scheduling/router.py`, and the `list_posts`, `get_post`, `give_feedback` and `delete_post` tools in `scheduling/tools.py`. `posts/reach_warnings.py` holds the pure text checks for Reach warnings (ADR 0032). `scheduling/reach_warnings.py` wraps them for Posts and Scheduled posts and checks timing against the User's other Scheduled posts, which `service.others_around` reads. `GET /posts/{id}`, `GET /posts/{id}/reach-warnings`, the scheduling routes and their tools answer with them, worked out on each answer.
- Publishing: `scheduling/` publishes Scheduled posts at most once (ADR 0007). `publishing.py` sequences and commits a publish for both Post now and the publisher, over the flush-only steps in `publish.py`; `media_sweep.py`, the pass's sweep of Media and their files, commits as it goes too; `publisher.py` is the publisher process's pass, loop and entry point, run as `python -m pumpkit.scheduling.publisher` (its own compose service).
- Frontend pages: routes in `pages/signedInRoutes.tsx`, each layout behind an `OnboardingGate` that routes by `GET /onboarding`'s `next_step` (ADR 0018). The Paywall (`/subscribe`, `pages/Paywall.tsx`) and Onboarding (`/onboarding`, `pages/Onboarding.tsx`) render in `pages/OnboardingLayout.tsx`, the consent page for AI apps (`/oauth/consent`, `pages/OAuthConsent.tsx`) in `pages/FocusedLayout.tsx` with no gate, everything else inside `pages/AppLayout.tsx`. New post with its ideas step (`features/briefs/`), the Brief page (`/briefs/:id`, `pages/BriefPage.tsx`), the Posts tabs (`features/posts/list/`) and each Post's page (panels, "Post to…" and inline edit in `features/posts/panels/`, `postTo/`, `edit/`), Persona (`features/positioning/`; the inactive `features/inspirationAuthors/` renders nowhere) and Settings (Plan, Profile and Connect AI apps cards from billing, account and connectedApps; xConnection supplies the shared recovery banner and provider). `features/scheduledPosts/` holds what they share about Scheduled posts. Page map in `docs/development.md`.
- X connection routes: `x_connection/sign_in_router.py` starts and completes unauthenticated X sign-in; `x_connection/router.py` starts same-account reconnection; `GET /x-connection` and `POST /x-connection/authorizations/complete` live in `scheduling/router.py` because they answer with the count of waiting Scheduled posts, and `x_connection` sits below `scheduling`.
- `backend/alembic/`: migrations.
- `backend/tests/`: the pytest suite, mirroring the package tree, with shared fixtures in `conftest.py`.
- `frontend/src/`: `pages/` (routes), `features/` (self-contained modules), `components/`, `services/` (API clients), `lib/`.
- `e2e/`: Playwright smoke tests, against the dev stack in `compose.dev.yml`.
- Self-hosting: `compose.yml` (the production stack), `compose.external-db.yml`, `infra/web/` (the web image: Caddy serving the built frontend), `scripts/setup.sh` (writes `.env`), `scripts/check-stack.sh` (smoke checks).
- Releasing and deploying: cut a release only with `sh scripts/release.sh`, as `docs/releasing.md` says (it runs `scripts/prepare-release.sh`, `scripts/tag-release.sh` and `.github/workflows/release.yml`). Deploying pumpkit.io follows `deploy.md` in the private `pumpkit-io/pumpkit-ops`, cloned at `../pumpkit-ops`.
- `docs/development.md`: project layout and recipes (Subscriptions, Scheduled posts, LLM calls, analytics events, branding).

## Rules

- Use the domain language in `GLOSSARY.md`. Read ADRs in `docs/adr/` before changing an area, and flag contradictions instead of silently overriding them.
- Work on a branch and open a PR that follows `.github/pull_request_template.md`. Never push to `main`.
- Every PR adds a line under `## [Unreleased]` in `CHANGELOG.md` saying what changes for Users or Self-hosters, with **Upgrade notes:** for any manual step an upgrade needs; a PR nobody running or using an Instance would notice gets the `no-changelog` label instead. CI checks it.
- Being in `GLOSSARY.md` doesn't make a term a proper noun. In text users read (UI copy, error messages, MCP tool descriptions and server instructions), capitalize by ordinary grammar: "your scheduled post", "Send feedback", "restore of version 3". Capitalize a term only at the start of a sentence, label or heading, in the name of a page, tab or button (Persona, Settings, New post, Post now, "Post to…"), or in a legal name (Terms, Privacy Policy). The legal documents keep their capitalized defined terms.
- Coding standards live in `CODING_STANDARDS.md` and are checked at review time.
- Backend call direction is `router → mediator → service`, never backwards. No DB queries in routers or mediators. Across areas, import only another area's service, models, schemas and domain modules, in ADR 0008's area order.
- Stripe webhook handlers never commit: `billing/mediator.handle_webhook` owns the transaction; raise to roll back.
- Frontend: storage keys and lock names go through `src/lib/storage.ts` / `APP_SLUG`; every analytics event is declared in `EVENTS` (`src/lib/analytics.ts`); token refreshes go only through `performRefresh()` in `src/services/apiService.ts`.

## Agent skills

### Issue tracker

Issues live in GitHub Issues on `pumpkit-io/pumpkit`, managed with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context: one root `GLOSSARY.md` plus `docs/adr/`. See `docs/agents/domain.md`.

### PR review

The required `review` check runs the `review-changes` skill on Claude Code, from `.github/workflows/sdlc-review-llm.yml`. It never runs on its own, because each run spends the maintainer's usage, and only a repository admin can start it. It reviews the branch's head commit, so a later push needs a new run.

When you have opened or updated a PR and expect no more pushes to it, check whether your `gh` login is an admin: `gh api repos/pumpkit-io/pumpkit --jq .permissions.admin`. If it is, start the review once with `gh workflow run sdlc-review-llm.yml --ref <branch>`, wait for the run (`gh run list --workflow sdlc-review-llm.yml --branch <branch> --limit 1`, then `gh run watch <id>`), and report its verdict and the link to its PR comment. On a blocking verdict, report the findings and ask before fixing and running it again. If your login isn't an admin, leave the review to a maintainer and say so. On a Release PR, `sh scripts/release.sh` starts the review itself, so start one there only when its `NEXT:` line says to.

### Code comments

Load the `code-comments` skill before writing or editing any comment.

### Worktrees

Never edit files or commit in the main checkout, even for a one-line change. Before your first file change or commit, load the `worktrees` skill and resolve a worktree for the work, then work and commit there. Release its lock when the work is committed. The one exception is a main-checkout path a skill names, such as `improve-codebase-architecture`'s notes.

### Dev stack

Agents start, check and stop their isolated app only through `scripts/dev-stack`: load the `dev-stack` skill when you need it running. Human personal testing uses plain Compose; agents leave that stack and its data alone. See `docs/agents/dev-stack.md`.
