# Contributing

Contributions are welcome for non-commercial learning, teaching, and research in accordance with the repository [LICENSE](LICENSE). By submitting a contribution, you agree that it is provided under the same license as the project. Do not include credentials, browser profiles, private exports, or third-party content without redistribution rights.

Before proposing a source adapter, document the official/public access path, platform terms, authentication and data fields, request behavior, stop conditions, deletion expectations, and test fixtures. Do not add bypasses for CAPTCHAs, access controls, account restrictions, or rate limits.

Run the unit suite before submitting:

```bash
python -m unittest discover -s tests -p 'test_*.py' -v
```
