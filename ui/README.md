# Frontend

Static browser UI (HTML, CSS, JS; no build step). It calls the backend only through `/v1/*`,
which `vercel.json` forwards to the backend API, so the browser sees one origin (cookies, no CORS).

Deploy: `vercel deploy --prod` from this folder. To point at another backend, change the two
`destination` URLs in `vercel.json`.
