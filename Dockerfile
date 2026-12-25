FROM python:3.13-slim AS backend
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY backend /app/backend
COPY workspaces/examples /app/workspaces/examples
COPY .agents/skills/qrs-backtest-ingest/scripts /app/.agents/skills/qrs-backtest-ingest/scripts
COPY THIRD_PARTY_NOTICES.md /app/THIRD_PARTY_NOTICES.md
COPY release/licenses/standard/CC-BY-4.0.txt /app/release/licenses/standard/CC-BY-4.0.txt
RUN pip install --no-cache-dir /app/backend
ENV QRS_WORKSPACE=/workspace
EXPOSE 8000
CMD ["sh", "-ec", "if [ ! -f /workspace/qrs-workspace.json ]; then qrs init --dir /workspace --with-demo; fi; exec qrs api serve --host 0.0.0.0 --port 8000"]

FROM node:24-slim AS frontend-build
WORKDIR /app
RUN npm install --global pnpm@11.7.0
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/.npmrc /app/frontend/
RUN cd frontend && pnpm install --frozen-lockfile
COPY frontend /app/frontend
COPY docs /app/docs
COPY release /app/release
COPY README.md THIRD_PARTY_NOTICES.md LICENSE COMMERCIAL.md /app/
RUN cd frontend && pnpm build

FROM node:24-slim AS frontend
WORKDIR /app/frontend
COPY --from=frontend-build /app/frontend /app/frontend
ENV QRS_WORKSPACE=/workspace QRS_SERVE_MODE=workspace QRS_TRUST_PRIVATE_NETWORK=true QRS_FRONTEND_HOST=0.0.0.0 QRS_BACKEND_HOST=backend QRS_BACKEND_PORT=8000
EXPOSE 16888
CMD ["node", "server/serve.mjs"]
