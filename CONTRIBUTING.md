# Contributing

Keep examples small and use synthetic inputs. Run tests with no real credentials.

```sh
python -m pip install '.[dev]'
python -m pytest -q
```

Include the version, the tool you called and the expected behavior in your report. For security issues, see [SECURITY.md](SECURITY.md).

The tools call Pulse's public API through the `pulse-ai` SDK. `tests/v2.yaml` is a copy of Pulse's public API document, which the eval tests check the tools against.
