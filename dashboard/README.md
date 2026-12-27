# Dashboard

React, Vite, TypeScript and Tailwind. It only talks to the OpsPilot API under `/api`.

```bash
npm ci
npm run dev                                        # proxies /api to localhost:8000
API_URL=http://localhost:8080 npm run dev          # ... or to the k3d cluster
npm run lint && npm run build
```

There is no login in the app. In public, put it behind basic auth (`ingress.basicAuth`): whoever can
open it can approve actions.
