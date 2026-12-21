# Contributing

Thanks for your interest in improving DevFlow AI Agent. Bug reports, documentation
improvements, and focused code contributions are welcome.

## Before you start

- Check the README and existing issues or pull requests to see whether the topic is
  already covered.
- For substantial changes or new integrations, open an issue first to discuss the
  scope and approach.
- Keep credentials, tokens, customer data, and other secrets out of issues, pull
  requests, logs, and commits. See [SECURITY.md](./SECURITY.md) for reporting
  vulnerabilities privately.

## Set up locally

The project supports Python 3.10 or newer. Use a virtual environment and install
the project dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

On Windows, activate the environment with `.venv\Scripts\activate`.

## Make and verify changes

1. Create a focused branch for your change.
2. Make the smallest coherent change that addresses the issue.
3. Add or update tests for changed behavior. Keep tests self-contained and do not
   require live Jira, DevOps, or LLM credentials.
4. Run the test suite:

   ```bash
   python -m unittest discover -s tests
   ```

5. Review your diff and confirm you have not included secrets, local settings,
   generated files, or unrelated changes.

## Open a pull request

Include a clear description of the problem and solution, link any related issue,
and note how you tested the change. Call out user-visible changes, configuration
changes, or limitations. Keep pull requests focused; update the README or other
documentation when behavior or setup changes.

By submitting a contribution, you agree that it is provided under the project's
[MIT License](./LICENSE).

## Community expectations

Be respectful and constructive in issues, reviews, and other project spaces. See
[CODE_OF_CONDUCT.md](./CODE_OF_CONDUCT.md) for the expectations that apply to
everyone participating in the project.
