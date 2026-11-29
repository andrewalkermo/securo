# Maintained MCP image for Securo v0.23.0

This branch is a compatibility release based on upstream `v0.23.0`. The forward
fix is proposed in <https://github.com/securo-finance/securo/pull/2027>.
MCP read adapters and the read-only monthly cash plan service differ; no application models or migrations change.

`Dockerfile.mcp` uses the exact official backend image digest supported by this
branch and copies the version-controlled source files at build time. There is
no startup patch script, runtime source rewriting or source-code bind mount.
Do not change the base image to `latest` without retesting compatibility.

## Build

From a clean checkout of this branch at a reviewed commit:

```sh
revision=$(git rev-parse HEAD)
docker build -f deploy/Dockerfile.mcp --build-arg SOURCE_REVISION="$revision" \
  -t "securo-mcp:$revision" .
```

Use that exact image tag for the `mcp-server` service in your deployment's
version-controlled Compose override. Keep its existing environment, secrets,
volumes, network, authentication and entrypoint. Its command must be the normal
`uvicorn mcp_server.main:app --host 0.0.0.0 --port 8765` command, without the old
`pocket_mcp_patch.py` step. Recreate only this service with `--no-deps` after
validating the merged Compose configuration and a read-only smoke test.

Keep deployment-specific configuration outside this public repository. Do not
commit environment files, secret files, financial exports, IDs or database dumps.

The production Compose file in this compatibility branch already selects this
build for `mcp-server`. Deploy from a pinned commit of this fork and retain the
normal environment/secrets of your installation. `pull_policy: build` ensures
that the local compatibility image is built from that checkout rather than
looked up in an unrelated registry. A deployment tool may relocate the build
context; verify its resolved configuration before deployment.

## Update and rollback

1. Fetch upstream releases and review the forward PR status.
2. For another Securo version, branch from that release and backport the reviewed
   read adapter fix. Reuse the service/query helpers rather than introducing a
   separate financial calculation engine.
3. Run the MCP tests, Ruff and ty, and build a new immutable image. Never replace
   the image behind an existing revision tag.
4. Validate against a copy/test environment, then change the deployment's image
   reference and recreate the MCP service. No database migration is introduced
   by this compatibility image.
5. Roll back by selecting the previous image and recreating the same service.
   Keep the previous image until the new deployment has been verified.

Remove this compatibility layer when an official release includes the fix.

## Validation

The initial adapter compatibility branch passed 90 selected MCP tests; the monthly plan version passed 108 selected tests, including synthetic
effective-date/override, ignored/opening-row, installment metadata and workspace
scope checks. Ruff and ty passed. The current dependencies were reused from an
isolated dev environment; production dependencies remain those in the pinned
official image.

The aggregate compatibility interface preserves the installed adapter behavior:
an explicit `accounting_mode` excludes ignored rows and synthetic opening rows;
transaction lists accept `exclude_ignored` and `exclude_opening_balance`.
The forward PR uses independently configurable filters in line with newer
upstream code. Consumers must follow the tool schema for the installed version.

The read-only monthly cash tool is documented in `docs/monthly-cash-plan.md`. It does not write future bank entries or guarantee unrecorded discretionary spending.
