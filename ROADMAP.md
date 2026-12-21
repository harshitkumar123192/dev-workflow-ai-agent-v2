# Roadmap

This roadmap describes possible next steps for DevFlow AI Agent. It is directional,
not a delivery schedule or a promise that every item will be implemented. Priorities
may change based on feedback and available capacity.

## Near-term opportunities

- **Run repository tests directly:** add an opt-in, clearly reported test command
  before changes are pushed or a pull request is created. Today, `run_tests`
  produces an LLM-based assessment; it does not execute the target repository's
  test suite.
- **Broaden automated coverage:** add focused tests around provider behavior,
  workflow transitions, and failure handling while keeping tests independent of
  live third-party services.
- **Improve contributor onboarding:** keep setup and contribution instructions
  accurate, and document common development and troubleshooting workflows.

## Longer-term opportunities

- **Additional integrations:** evaluate other work-tracker and source-control
  providers through the existing provider interfaces.
- **Policy and audit controls:** explore configurable approval rules and clearer
  records of workflow decisions and actions.
- **Specialist workflow agents:** assess whether delegated, specialized agents
  improve the workflow while preserving human review and predictable controls.
- **Hosted multi-user operation:** design authentication, authorization, secret
  management, isolation, and deployment safeguards before considering a shared
  service. The current web application is local-only and intended for one user.

## Suggesting a roadmap item

Open an issue describing the problem, the users affected, and the outcome you
would find useful. For substantial changes, discuss the approach before beginning
implementation. See [CONTRIBUTING.md](./CONTRIBUTING.md).
