# Test fixtures

- `voice.ogg` is a 13-second Ukrainian audio clip synthesized by Gemini TTS. It contains no recording of a real voice.
- `postiz_routes.json` lists every controller route of the Postiz fork for `test_postiz_gate.py`. Refresh it on every rebase of the fork: `python3 scripts/extract_postiz_routes.py /path/to/postiz-cf > tests/fixtures/postiz_routes.json`. The script's output matched it on 2026-12-27.
- `postiz_routes_v2.31.0.json` is the same list for the version prod runs. When the prod image changes, run the script on the sources of the new version, name the file after it, put the name into `FIXTURES` of the test and delete the old file. Then compare the handler of every open row with the new sources: a route can start to write or call out under the same path.
