# Changelog

All notable changes to this package are documented here. This project follows [Semantic Versioning](https://semver.org).

## 1.1.0

- The mapping also accepts `app-prefix`, `data-type` and `required-keys`, and the Node.js names (`appPrefix`, `dataType`, `requiredKeys`), so Node.js and Python apps can share one `parameters.json`. For the names with hyphens, the Node.js package must be 1.1.0 or later.

## 1.0.0

First release. It does the same job as version 1.0.1 of the Node.js package [`@rahulbuilds/aws-params-secrets-loader`](https://www.npmjs.com/package/@rahulbuilds/aws-params-secrets-loader), with the same mapping groups, rules, error codes and `CONFIG_OVERRIDE_*` variables.

- Regular functions for Flask, Django and scripts, and `_async` ones for FastAPI.
- Background refresh keeps working in forked workers (`gunicorn --preload`).

Differences from the Node.js package are listed in the [README](README.md#coming-from-the-nodejs-package).
