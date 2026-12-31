# Where install packages come from

The repository is public. Every CI artifact can be downloaded by anybody with a GitHub account, so CI uploads no plain install package (#2098).

| Package | Where to get it |
|---|---|
| Z2 kit of main | SWPC, `/storage/projects/plasma/deploy/releases/<version>-<commit>`; the archive job stores it and checks its SHA-256 |
| Z2 kit of a PR; Controller for Linux, Windows and macOS | CI artifact `<name>-sealed`, encrypted; opened on SWPC |
| Controller wheels on SWPC | built on SWPC |

Open a sealed artifact on SWPC. Every SHA-256 is checked:

```bash
tools/ci/seal-packages.sh open DOWNLOADED_DIR NEW_DIR PRIVATE_KEY
```

- CI encrypts for the certificate `release/package-recipient.pem`. The private key is only on SWPC and in its backup, never in GitHub. **Without the certificate CI uploads no package at all;** it only writes the SHA-256 to the summary.
- Files for a later job of the same run go through the CI cache (`.github/actions/run-files-*`).
- `plasma-component-v1-*` and the PR candidates of components are still plain artifacts. See #2098.
