# GA6 Night Chart Cloud Watcher

Automated cloud watcher and multimodal solver running on GitHub Actions.

- **Zero-token polling**: `watch_loop.py` checks the status endpoint every 30 seconds inside scheduled workflow runs (`*/20 * * * *`) without installing browsers or calling an LLM while closed.
- **Autonomous solver**: When the chart opens, `cloud_solver.py` captures the rendered page via headless Chrome + Playwright, inspects DOM/chart library state and hover tooltips using Gemini multimodal tool calling, validates and publishes `report.json`, `README.md`, and `extract.txt` in a clean commit on branch `report`, submits the commit permalink, retries if needed, and saves the final exam score.
