# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

RakeFlow is a multi-tenant SaaS for managing poker clubs. It tracks cash game sessions, tournaments, player transactions, rake collection, and financial distribution. The codebase is in Spanish (comments, some variable names). Read `PRODUCT.md` (users, voice, product rules) before changing UI, copy or product behavior.

## Architecture

- **Backend**: Python FastAPI with async SQLAlchemy (asyncpg) and PostgreSQL. Entry point: `app/main.py`.
- **Frontend**: React 19 + Vite + Tailwind CSS 4, located in `poker-frontend/`. No TypeScript — uses JSX.
- **Auth**: JWT tokens (python-jose) with Argon2 password hashing. Token stored in localStorage, attached via axios interceptor.
- **DB Migrations**: Alembic (config in `alembic.ini`, scripts in `alembic/`).
- **Deployment**: Backend on Railway (Procfile: `uvicorn app.main:app`). Frontend on Vercel (SPA rewrite in `vercel.json`).

## Key Domain Model (app/models.py)

Multi-tenant via `club_id` on most tables. Hierarchy: Club -> Users/Players/Sessions/Tournaments. Sessions contain Transactions. DistributionRules define how rake is split (fixed, percentage, quota). Tournaments have their own player registrations (TournamentPlayer) with rebuys/addons tracking.

## Development Commands

### Backend
```bash
# Start backend (requires DATABASE_URL and SECRET_KEY env vars)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Database: local Postgres via Docker (host port 5433)
docker-compose up -d

# Alembic migrations: hand-written idempotent SQL, never --autogenerate (see /crear-migracion)
alembic upgrade head

# Tests: standalone scripts (no pytest). The `pruebas` check runs them on every PR against a
# temporary database. List new test_*.py / e2e_*.py in scripts/run_ci_tests.py or it fails.
# That runner DROPS the local database; to run one script, read its header first
python scripts/test_rebalance_min5.py
```

### Frontend
```bash
cd poker-frontend
npm install
npm run dev      # Vite dev server on :5173
npm run build    # Production build
npm run lint     # ESLint
```

## Backend Structure

- `app/routers/` — Route modules. Club operation: auth, users, players, sessions, transactions, tournaments, blind_templates, dealers, config. Money and reporting: payments (Wompi), stats, history, reports, audit. Own panels: dealer_self (`/dealer`), player_self (`/player`), push. No login: public (`/public`)
- `app/models.py` — All SQLAlchemy models and enums
- `app/schemas.py` — Pydantic request/response schemas
- `app/services.py` — Shared money calculations (dealer shift pay, partner percentages, tournament pot and rake, jackpot). Rake distribution itself lives in `routers/sessions.py` (session close) and `routers/stats.py` (weekly)
- `app/player_stats.py` — Player rankings, investment, badges and streaks
- `app/subscription_ledger.py`, `app/subscription_renewals.py`, `app/payments_wompi.py` — Club subscription billing
- `app/database.py` — Async engine setup, session factory, `get_db` dependency
- `app/dependencies.py` — Auth/permission dependencies
- `app/auth_utils.py` — JWT creation, password hashing

## Frontend Structure

- `poker-frontend/src/App.jsx` — Router and auth guard. Dashboard views: game, history, finance, ranking, players, crecimiento, team, config.
- `poker-frontend/src/api/axios.js` — Axios instance with auth interceptor (BASE_URL defaults to localhost:8000)
- `poker-frontend/src/api/services.js` — API service functions
- `poker-frontend/src/pages/` — Routed pages: landing, auth, setup, subscription, public club/tournament/TV pages, dealer and player workspaces
- `poker-frontend/src/components/` — Main UI: GameControl (live session), TransactionManager, KPIDashboard, TournamentPlayerTable, WeeklyReport, etc.

## Environment Variables

- `DATABASE_URL` — PostgreSQL connection string (required). The app converts `postgres://` and `postgresql://` to `postgresql+asyncpg://`; `alembic/env.py` only converts `postgresql://`.
- `SECRET_KEY` — JWT signing key (required; the app fails to start without it).
- `ALLOWED_ORIGINS` — Comma-separated CORS origins. Without it only localhost is allowed.
- `VITE_API_URL` — Backend URL for the frontend.
- Integrations: `WOMPI_*` (payments), `RESEND_*` and `FRONTEND_URL` (email and links), `TWILIO_*` (phone verification), `VAPID_*` (push), `SENTRY_*`, `INTERNAL_CRON_TOKEN` (cron endpoints).

## Important Notes

- Tables are auto-created on startup via `metadata.create_all` (in addition to Alembic migrations).
- Merging to `main` deploys to production and runs `alembic upgrade head` on the live database (`Procfile`). See the merge rule under "Agentes y skills".
- CORS origins come from `ALLOWED_ORIGINS` (`app/main.py`).
- `SECRET_KEY` is read from the environment (`app/auth_utils.py`); never hardcode it.
- All database operations are async (AsyncSession). Use `await` with all DB calls.
- The frontend uses conditional rendering (not nested routes) to switch between views in the dashboard.

## Agentes y skills: cuándo usar cada uno

La sesión principal coordina. Usa `product-manager` antes de programar, los revisores antes de abrir o actualizar un PR (según el diff) y `qa-engineer` antes de fusionar:

| Cuándo | Usa |
|---|---|
| Llega una función, un arreglo o un cambio de comportamiento sin criterios de aceptación | Agente `product-manager` |
| El cambio toca endpoints, queries (ORM o `text()`), `app/dependencies.py` o la capa pública | Agente `tenant-isolation-reviewer` |
| El cambio toca plata: torneos, transacciones, cierre de caja, reparto, pago a dealers, suscripciones Wompi, o su cálculo en el frontend | Agente `financial-integrity-reviewer` |
| El cambio toca ambas cosas | Los dos en paralelo, sobre el mismo diff |
| El cambio toca el schema de la DB | Skill `/crear-migracion`. Solo la invoca Juan David: pídesela, no escribas la migración por tu cuenta |
| Solo textos, estilos o documentación | Ningún revisor |
| El PR está terminado y `pruebas` en verde | Agente `qa-engineer`, desde un hilo que no lo programó |

- Un BLOCKER se corrige y se vuelve a pasar ese mismo revisor. Los WARN que no se corrijan van en la descripción del PR.
- Los agentes solo informan: los cambios los hace la sesión principal. Después de un RECHAZADO o de otro commit, QA se repite.
- Flujo: tarea con criterios, rama, revisores, PR, check `pruebas` en verde, QA independiente, merge y, cuando termine el deploy, skill `smoke-prod`.
- Quién fusiona depende del nivel del cambio, definido en `.claude/agents/product-manager.md`. VERDE y AMARILLO: el coordinador, solo si `pruebas` y QA pasan. ROJO: decide Juan David. Ante la duda entre dos niveles, el más alto, y nunca se divide un cambio para bajarlo de nivel. Quien escribió el PR no lo fusiona por su cuenta.
- Nadie fusiona si `pruebas` no está en verde. Es una regla de trabajo: GitHub no lo impide, así que compruébalo en el último commit del PR antes de fusionar.
- `pruebas` migra una base vacía: una migración que solo falla con datos existentes pasa en verde. Revísala a mano.
- Nunca uses datos reales de clubes o jugadores: ni en pruebas, ni en análisis, ni en ejemplos. Trabaja con datos inventados.
- Los hooks corren solos: `protect-paths.py` bloquea editar `.env`, lockfiles y migraciones existentes; `validate-file.py` revisa cada `.py`, `.js` o `.jsx` editado. Si un hook bloquea algo, no lo esquives por Bash.
