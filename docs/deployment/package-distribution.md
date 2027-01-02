# Where install packages come from

The repository is public. Every CI artifact can be downloaded by anybody with a GitHub account, so **CI uploads no install package and no Programmer Package without the approval of the Owner** (#2098). CI builds and tests them and writes their SHA-256 to the run summary.

| Package | Where to get it |
|---|---|
| Z2 kit of main | the release archive on SWPC, set `<version>-<commit>`; the archive job stores it and checks its SHA-256 |
| Controller on SWPC | built on SWPC |
| Z2 kit of a PR; Controller for Linux, Windows and macOS | no download; build it on a PLASMA machine of that system |

- Files for a later job of the same run go through the CI cache (`.github/actions/run-files-*`).
- Components that a later run takes over (`plasma-component-v1-*` and the PR candidates) are still artifacts. See #2098.
