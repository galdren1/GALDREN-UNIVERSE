# Contributing to GALDREN UNIVERSE

Use an isolated local database and a dedicated test bot. Real user data, private configuration, credentials and production logs belong outside Git.

1. Make a focused change from main and open a pull request.
2. Run `python -W error::ResourceWarning -m unittest discover -v`.
3. Describe what changed and how you checked it. Include a regression test when changing access rules or business logic.
4. Use synthetic data for screenshots and examples.

Report security problems privately as described in [SECURITY.md](SECURITY.md).
