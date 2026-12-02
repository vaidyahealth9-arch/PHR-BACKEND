# Vaidya PHR Backend (`phr_backend1`) — Agent Instructions

> Inherits root rules from [`../../AGENTS.md`](file:///../../AGENTS.md).

## 1. Stack & Conventions
- **Tech:** Python 3.12, FastAPI, Pydantic, PostgreSQL (`phr-postgres:5433`).
- Keep API routers thin (request validation + dependency injection) and isolate database/business logic in service modules.
- Enforce patient/user authorization checks on every clinical record, report, and ABHA/PHR endpoint.
- Never hardcode LIMS/PHR environment secrets or clinical thresholds; read from environment/database configuration.
