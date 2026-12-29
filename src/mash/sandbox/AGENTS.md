# AGENTS Guide for `src/mash/sandbox`

## What Must Stay True
- `SandboxManager` is the only caller of a `SandboxProvider`, and the only way into a sandbox. Every call into a sandbox goes from the manager to the daemon directly, never through provider code.
- `ContainerManager.start()` prepares the provider in the background and tries again until `provider.prepare()` succeeds, for a provider an app passes to `host.configure_sandboxes` as for the built-in one. The host's startup never waits for it.
- `provider.ensure()` is not called until `prepare()` has succeeded: a call waits a few seconds, then gets the unavailable error. A workflow step waits longer, since no model is there to try again.
- Every call the manager makes to a daemon sends the endpoint's `headers` and `Authorization: Bearer <policy token>`. `SandboxEndpoint` refuses headers that set `Authorization`.
- The daemon checks the sandbox token on websocket connections as on HTTP requests: only `/health` takes none.
- An operator's shell (`/shell`) runs only as an agent that has used the sandbox, or as root, with `/exec`'s clean environment. The host serves it only with `MASH_SANDBOX_SHELL=1`.

## Provider Contract
Every `SandboxProvider`, Mash's or an app's, keeps these:
- **Image and daemon.** The sandbox runs Mash's sandbox image (`default_sandbox_image()` or `MASH_SANDBOX_IMAGE`) with `mash sandbox serve` on port 9000 as root. Its environment holds `MASH_SANDBOX_TOKEN` (`derive_sandbox_token(host_secret, policy_id)`) and nothing from the host.
- **One per policy.** `ensure` finds the policy's sandbox before creating one, so a policy never has two.
- **Files.** `/home/agent/workspaces` is storage that outlives `stop`. `delete` removes it.
- **Isolation.** Code in one policy's sandbox cannot reach another policy's sandbox or any browser.
- **Reachable.** `ensure` returns a `base_url` the host can reach, served over HTTPS whenever it leaves the host's machine or private network.
- **Headers.** Endpoint `headers` grant access to that one sandbox and nothing wider, never an account-wide key: the daemon's `/ports` proxy passes them on to servers the agent runs in the sandbox.
- **Ready.** `ensure` returns only once `/health` answers (`wait_healthy`). It is never called twice at once for one policy.
- **Found again.** Sandboxes carry the labels from `sandbox_labels` (`mash.sandbox.policy`, `mash.namespace`), and `list` returns this namespace's sandboxes, running or stopped, so the host adopts running ones after a restart.
- **Close.** `close` releases the provider's clients and leaves sandboxes running.

## Change Rules
- Keep `provider.py` free of any one runtime's code: Docker code lives in `docker.py` and `docker_engine.py`.
- `cloud.py` names no vendor and imports no vendor SDK. Rules a vendor has no say in (the spec, the token, HTTPS, the health wait) live in `CloudSandboxProvider`, not in the methods a subclass writes.
- If the provider contract changes, update this file, `README.md`, `DockerSandboxProvider`, `CloudSandboxProvider` and `mash.testing.sandboxes.LocalSandboxProvider` together.

## Minimal Validation
- `pytest tests/mash/sandbox`
- Run one `run_code` call against a real Docker sandbox when `docker.py` or the daemon changes.
