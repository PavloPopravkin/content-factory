# Test fixtures

- `voice.ogg` is a 13-second Ukrainian audio clip synthesized by Gemini TTS. It contains no recording of a real voice.
- `postiz_routes.json` lists every controller route of the Postiz fork for `test_postiz_gate.py`. Refresh it on every rebase of the fork: `python3 scripts/extract_postiz_routes.py /path/to/postiz-cf > tests/fixtures/postiz_routes.json`. The first list (2026-12-27) was transcribed by hand from a `grep` of the decorators; the script has not been run yet.
