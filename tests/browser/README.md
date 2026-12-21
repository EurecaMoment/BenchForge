[Chinese translation](README_zh.md)

# Workbench browser regression

These tests mount the production React workbench components in a real headless browser. The transport uses a temporary loopback server with synthetic media, sensor rows and capture annotations. It exercises polling and rendered evidence without loading deployed sessions.

Run from the repository root after installing the DSH build dependencies.

On Ubuntu CI with Chrome available, install the test runtime in a disposable directory.

```bash
npm install --prefix "$RUNNER_TEMP/benchforge-browser" --no-package-lock react@18.3.1 react-dom@18.3.1 puppeteer-core@23.11.1
export BENCHFORGE_BROWSER_MODULES="$RUNNER_TEMP/benchforge-browser/node_modules"
export BENCHFORGE_BROWSER_EXECUTABLE="$(command -v google-chrome || command -v chromium)"
node tests/browser/build.mjs
node tests/browser/run.mjs
```

For an image without a browser, install `puppeteer@23.11.1` instead of `puppeteer-core@23.11.1`. Its install script downloads Chrome. Set the browser executable from `require(process.env.BENCHFORGE_BROWSER_MODULES + '/puppeteer').executablePath()`.

An existing BenchForge Three.js runtime can be used through `BENCHFORGE_THREEJS_RUNTIME`. The default React lookup uses the pinned native harness dependencies. Browser processes use a unique profile and release it when the test ends.

Artifacts are written to `logs/browser-results.json`, `logs/browser-results.png` and `logs/browser-document.html`. A failed check exits with a nonzero status. The assertions cover unchanged snapshots, active and hidden polling, query cancellation, actual viewport visibility, declared public evidence, related-image and answer tabs, image/video retry, and paired capture RGB plus native annotation.
