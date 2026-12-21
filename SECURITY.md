# Security Policy

## Supported versions

Security reports are welcome for the current version of this repository. There
is no separate published support window for older versions; use the latest
available code when possible.

## Reporting a vulnerability

Please report suspected vulnerabilities privately rather than opening a public
issue. If private vulnerability reporting is enabled for this repository, use
the **Report a vulnerability** option on the
[GitHub Security tab](https://github.com/harshitkumar123192/dev-workflow-ai-agent-v2/security).
If that option is unavailable, contact the repository owner privately through
[GitHub](https://github.com/harshitkumar123192).

Include, when safe to do so:

- A description of the affected component and potential impact.
- Steps to reproduce or a minimal proof of concept.
- The version or commit tested and any relevant configuration.

Do not include real credentials, tokens, personal information, or other secrets
in a report. Redact them and use disposable test credentials for reproduction.
Please allow time for investigation and a fix before sharing details publicly.

## Scope and safe testing

The application connects to external Jira, LLM, Azure DevOps, and GitHub services.
Test only systems and accounts you own or are authorized to use. The web
application is designed for local, single-user use; do not expose it to a network
as a security test or as a deployment.
