# Website

The React and Vite user interface of [Marine Pollution Intelligence](../README.md).

```bash
npm ci
npm run dev      # http://localhost:5173, sends /api to a local API on port 8000
npm run lint
npm test
npm run build
npm run test:e2e # real browser; first run: npx playwright install chromium
```

`VITE_API_BASE_URL` sets the API address for a build, ending in `/api`. It is read when the site is built, not when it runs. See [`.env.example`](.env.example).

- `src/api.js`: every call to the API
- `src/components/`: the pages (`tabs/`), map and dialogs
- `src/lib/`: sign-in, theme and page addresses
- `src/test/` and `e2e/`: tests
