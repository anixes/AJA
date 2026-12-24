# AJA Runtime Operator Console (Web Dashboard)

This package contains the interactive Web Operator Console for **AJA (Assistant of Joint Agents)**. It provides a visual dashboard for monitoring and controlling autonomous agent swarms, durable execution pipelines, and priority task desks.

---

## Features

- **Priority Desk & Executive Priority Engine:** Multi-factor scoring across active tasks (`GET /priority/engine`), search/filtering (`All Active` / `Top 3 Focus`), and task creation, completion, and archival (`POST /memory/tasks`, `/complete`, `/archive`).
- **Swarm Mission Delegation & Worker Recommender:** Rank registered workers for an objective (`POST /workers/recommend`) and dispatch missions with an auto-generated Definition of Done and delegation brief (`POST /swarm/run`).
- **Active Arrow Batons:** Live view of delegation briefs and active handover batons (`GET /runtime/batons`).
- **CommandGuard Safety Gate (OITL):** Inspect and approve or deny pending shell approval requests (`GET /status`, `POST /runtime/approve`, `POST /runtime/deny`).
- **Workers Registry & Replay Event Journal:** View registered worker capabilities, reset defaults (`GET /workers`, `POST /workers/seed`), and inspect the append-only runtime event journal (`GET /runtime/events`).

---

## Directory Structure

```
web/
├── public/
│   └── index.html          # Standalone 2-tab operator console with Tailwind CSS and dark-mode design
├── server.ts               # Express 5 + WebSocket thin proxy forwarding to the AJA Python bridge
├── package.json            # Node.js dependencies (express, ws, cors, dotenv)
├── tsconfig.json           # TypeScript configuration
├── metadata.json           # App metadata
└── README.md               # Getting started and integration documentation
```

---

## Getting Started

### Prerequisites
- Node.js (v20+ recommended)
- npm or bun

### Installation
```bash
cd web
npm install
```

### Environment Configuration
Create a `.env` file in the `web` directory (or use root `.env`):
```env
PORT=3000
AJA_BRIDGE_URL=http://127.0.0.1:8000
```

### Running the Dashboard
```bash
npm run dev
```
The console will be accessible at: `http://localhost:3000/#token=<AJA_API_TOKEN>` (the token fragment is stored in `localStorage.aja_api_token` and stripped from the address bar via `history.replaceState`).

---

## Architecture & Integration with AJA Core

The Web Operator Console connects to the Python core in two ways:
1. **Thin Proxy Dev/Web Server:** `server.ts` serves static assets from `web/public/` and proxies HTTP and WebSocket traffic to `AJA_BRIDGE_URL` (default `http://127.0.0.1:8000`).
2. **Integrated Core Mode:** AJA's FastAPI bridge (`libs/aja-core/aja/api/bridge.py`) separately mounts `libs/aja-core/aja/api/static/` (the embedded Mission Control UI) at `/app` and serves its `index.html` at `/`. It does not serve `web/public/`; run `web/server.ts` for this Operator Console.
