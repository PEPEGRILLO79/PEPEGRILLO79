# Security policy

This repository holds a personal GitHub profile README plus a small amount of
automation (`.github/workflows`, `.github/scripts`). Nothing is shipped as a
product and no user data is stored here.

## Reporting a vulnerability

Report privately through GitHub Security Advisories:
[Report a vulnerability](https://github.com/PEPEGRILLO79/PEPEGRILLO79/security/advisories/new).

Please do not open a public issue or pull request for a security problem.

## Scope

In scope:

- `.github/workflows/update-language-snapshot.yml` and
  `.github/scripts/update_language_snapshot.py`, which run with
  `contents: write` and commit to `main`
- any other workflow or script added later that runs with repository write
  access or handles credentials

Out of scope:

- the wording, badges or links of the profile README: a wrong link, a typo or
  an external service being down is not a security report

## Supported versions

Only the current `main` branch is maintained.
