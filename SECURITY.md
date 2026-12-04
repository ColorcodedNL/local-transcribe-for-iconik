# Security

## Reporting a vulnerability

Please report security problems privately through GitHub: the **Security** tab of this repository › **Report a vulnerability**. Do not open a public issue for them.

Useful to include: the version (Local Transcribe › About), your macOS version, what you did, and what happened.

You get an answer within a week. A fix goes out as a code update or a new release, and the release notes credit you unless you prefer otherwise.

## Supported versions

Only the latest release gets fixes. Installed apps offer updates themselves; apps older than 0.7.1 need the dmg from the [releases page](https://github.com/ColorcodedNL/local-transcribe/releases).

## How updates are protected

Code updates are signed, and the app checks the signature against the public key it was built with, at installation and at every start. Release files cannot be changed once a release is published. What ships, with versions, is in [docs/SBOM.md](docs/SBOM.md) and in a CycloneDX file with every release.
