# Changelog

This file is generated automatically by
[release-please](https://github.com/googleapis/release-please) from
[Conventional Commits](https://www.conventionalcommits.org/) landed on `main`.
Do not edit it by hand.

Mash follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html). While
Mash is pre-1.0, breaking changes (`feat!:` / `fix!:` / a `BREAKING CHANGE:`
footer) bump the **minor** version; once 1.0.0 ships they bump the major.

## [0.56.0](https://github.com/imsid/mashpy/compare/mashpy-v0.55.1...mashpy-v0.56.0) (2026-12-31)


### Features

* **companion:** give the companion the app's Cortex profile ([#392](https://github.com/imsid/mashpy/issues/392)) ([61a0a06](https://github.com/imsid/mashpy/commit/61a0a06e61926cac330fdac684d8fd5126f38929))
* **companion:** let several agents take turns on one message ([#395](https://github.com/imsid/mashpy/issues/395)) ([9da3119](https://github.com/imsid/mashpy/commit/9da3119ab68a5ecb4688277090e724712829ca23))
* **companion:** send a message to several agents in turn when it needs them ([#396](https://github.com/imsid/mashpy/issues/396)) ([5e318e0](https://github.com/imsid/mashpy/commit/5e318e02077f24483a02327018f669be4a751d17))


### Bug Fixes

* **cli:** show every agent of a message in /trace ([#398](https://github.com/imsid/mashpy/issues/398)) ([5685e08](https://github.com/imsid/mashpy/commit/5685e08326dc2d2f5aadd3058b254588ec9463d1))
* **memory:** match any word in the searches agents write ([#390](https://github.com/imsid/mashpy/issues/390)) ([addc809](https://github.com/imsid/mashpy/commit/addc809612101b5c1e9763ad6fefe7f6bd1b81c1))
* **runtime:** keep a cancelled request's message in the conversation ([#393](https://github.com/imsid/mashpy/issues/393)) ([e630075](https://github.com/imsid/mashpy/commit/e63007520537684a11f31abd26cf766d4eb54792))
* **runtime:** stop on shutdown even when a cancel is lost in a query ([#397](https://github.com/imsid/mashpy/issues/397)) ([10ce4b3](https://github.com/imsid/mashpy/commit/10ce4b3fb4bbf62793f3df67ae75f996fca795aa))

## [0.55.1](https://github.com/imsid/mashpy/compare/mashpy-v0.55.0...mashpy-v0.55.1) (2026-12-30)


### Bug Fixes

* **cortex:** let builds run on a schedule and finish within their steps ([#383](https://github.com/imsid/mashpy/issues/383)) ([3c7aaff](https://github.com/imsid/mashpy/commit/3c7aaff8b199fd5fb4dc8f6c51d8014df02b9ce1))

## [0.55.0](https://github.com/imsid/mashpy/compare/mashpy-v0.54.1...mashpy-v0.55.0) (2026-12-30)


### Features

* **cortex:** build memory from what users said, not tool results ([#382](https://github.com/imsid/mashpy/issues/382)) ([2aed0ec](https://github.com/imsid/mashpy/commit/2aed0ecbc7bd9b7703315a5febb007cba6351690))


### Documentation

* **posts:** open each post by explaining its topic ([#380](https://github.com/imsid/mashpy/issues/380)) ([413d07a](https://github.com/imsid/mashpy/commit/413d07a0268086872856e4bdf02d2b23452f3fba))

## [0.54.1](https://github.com/imsid/mashpy/compare/mashpy-v0.54.0...mashpy-v0.54.1) (2026-12-29)


### Bug Fixes

* **runtime:** hold each agent's port and check which agent answers ([#376](https://github.com/imsid/mashpy/issues/376)) ([94bd13c](https://github.com/imsid/mashpy/commit/94bd13ce73289a16a9bd11f5469b558c754805a9))
* **runtime:** start agents faster, and start the host without one that fails ([#377](https://github.com/imsid/mashpy/issues/377)) ([91019e3](https://github.com/imsid/mashpy/commit/91019e32fdb3b2568badef262c4a5c2d0ccbe4de))
* **sandbox:** download the sandbox and browser images after the host starts ([#378](https://github.com/imsid/mashpy/issues/378)) ([a7a9e7c](https://github.com/imsid/mashpy/commit/a7a9e7c8ec58f19ff46f17412bad2ab2276f8816))

## [0.54.0](https://github.com/imsid/mashpy/compare/mashpy-v0.53.0...mashpy-v0.54.0) (2026-12-28)


### Features

* **cortex:** let apps guide what the curator keeps ([#366](https://github.com/imsid/mashpy/issues/366)) ([a8e550e](https://github.com/imsid/mashpy/commit/a8e550e00263fe5ab2f3729b2bd2c42881441650))


### Bug Fixes

* **workflows:** tell a run's agents and code steps which session started it ([#368](https://github.com/imsid/mashpy/issues/368)) ([34bfc55](https://github.com/imsid/mashpy/commit/34bfc557cc8451af544368abf48fe4e4dcdb4ba4))

## [0.53.0](https://github.com/imsid/mashpy/compare/mashpy-v0.52.1...mashpy-v0.53.0) (2026-12-27)


### ⚠ BREAKING CHANGES

* require python 3.12 and run CI tests in parallel ([#362](https://github.com/imsid/mashpy/issues/362))

### build

* require python 3.12 and run CI tests in parallel ([#362](https://github.com/imsid/mashpy/issues/362)) ([32d8849](https://github.com/imsid/mashpy/commit/32d8849292e16b2f52c8896e795cfee8524f794c))


### Bug Fixes

* **browser:** leave Chromium's headless shell out of the browser image ([#361](https://github.com/imsid/mashpy/issues/361)) ([faef2b4](https://github.com/imsid/mashpy/commit/faef2b45b27d7b0500abc7be39a0cd441d804611))
* **cortex:** give the curator room to finish its answer ([#364](https://github.com/imsid/mashpy/issues/364)) ([42ec4d8](https://github.com/imsid/mashpy/commit/42ec4d8c50afea8ed399ba58940ac491c16db4de))

## [0.52.1](https://github.com/imsid/mashpy/compare/mashpy-v0.52.0...mashpy-v0.52.1) (2026-12-24)


### Bug Fixes

* **cli:** keep numbered lists that continue under a new label ([#359](https://github.com/imsid/mashpy/issues/359)) ([d27c347](https://github.com/imsid/mashpy/commit/d27c34764de4b6a443433e2ff11912dfaa1dd304))

## [0.52.0](https://github.com/imsid/mashpy/compare/mashpy-v0.51.0...mashpy-v0.52.0) (2026-12-22)


### Features

* **cli:** let an app ship a public key and choose its commands ([#357](https://github.com/imsid/mashpy/issues/357)) ([e1aff9f](https://github.com/imsid/mashpy/commit/e1aff9fe4c7dd0ebdf200b8ebeecd118197f07b6))

## [0.51.0](https://github.com/imsid/mashpy/compare/mashpy-v0.50.0...mashpy-v0.51.0) (2026-12-21)


### ⚠ BREAKING CHANGES

* **companion:** record each model call decide() makes as its own step ([#355](https://github.com/imsid/mashpy/issues/355))

### Bug Fixes

* **companion:** record each model call decide() makes as its own step ([#355](https://github.com/imsid/mashpy/issues/355)) ([970ba9f](https://github.com/imsid/mashpy/commit/970ba9f59c7109ec75052ecee5c815f38927a2f6))

## [0.50.0](https://github.com/imsid/mashpy/compare/mashpy-v0.49.1...mashpy-v0.50.0) (2026-12-20)


### ⚠ BREAKING CHANGES

* **runtime:** decision agents, and a companion that routes with a decision model ([#353](https://github.com/imsid/mashpy/issues/353))
* **companion:** let apps replace the companion; agent metadata moves onto AgentSpec ([#351](https://github.com/imsid/mashpy/issues/351))

### Features

* **companion:** let apps replace the companion; agent metadata moves onto AgentSpec ([#351](https://github.com/imsid/mashpy/issues/351)) ([fdfa96d](https://github.com/imsid/mashpy/commit/fdfa96d0c54a3561fe9059d9836331133f8c4017))
* **runtime:** decision agents, and a companion that routes with a decision model ([#353](https://github.com/imsid/mashpy/issues/353)) ([0a03b60](https://github.com/imsid/mashpy/commit/0a03b6029f7f776e6c54791226720c8fe14de0bd))


### Bug Fixes

* **admin:** keep workflow run rows on one line ([#349](https://github.com/imsid/mashpy/issues/349)) ([0854ccf](https://github.com/imsid/mashpy/commit/0854ccfb4091757a20ac9a1c7de8ea5d2ea94cb1))
* **admin:** refresh an expanded session's traces and board on Logs ([#347](https://github.com/imsid/mashpy/issues/347)) ([6e9eaed](https://github.com/imsid/mashpy/commit/6e9eaed9b29e27e85840ebd00c70f60fc6596808))
* **browser:** keep each request's tab visible so its clicks don't time out ([#343](https://github.com/imsid/mashpy/issues/343)) ([6d6c961](https://github.com/imsid/mashpy/commit/6d6c961c0e148b8cafafb75990378ed645764237))

## [0.49.1](https://github.com/imsid/mashpy/compare/mashpy-v0.49.0...mashpy-v0.49.1) (2026-12-14)


### Bug Fixes

* **browser:** report late downloads and fail fast when Playwright MCP dies ([#340](https://github.com/imsid/mashpy/issues/340)) ([f0465a5](https://github.com/imsid/mashpy/commit/f0465a51bff684ddc00b03eac4b5beebc09f413a))

## [0.49.0](https://github.com/imsid/mashpy/compare/mashpy-v0.48.0...mashpy-v0.49.0) (2026-12-14)


### Features

* **tools:** $file references and tool-owned call previews ([#337](https://github.com/imsid/mashpy/issues/337)) ([745ffae](https://github.com/imsid/mashpy/commit/745ffae79ba043b9dde419502421af287ec6e6e0))


### Bug Fixes

* **tools:** short previews for list arguments; page worklist_get ([#335](https://github.com/imsid/mashpy/issues/335)) ([f3c58e9](https://github.com/imsid/mashpy/commit/f3c58e9c907235f9644a64ba1f487534719861e2))


### Documentation

* **posts:** add a Worklists post under Architecture ([#333](https://github.com/imsid/mashpy/issues/333)) ([5c3a2fb](https://github.com/imsid/mashpy/commit/5c3a2fb3f4ca5655df8346ddb1576d85a35d1a61))

## [0.48.0](https://github.com/imsid/mashpy/compare/mashpy-v0.47.0...mashpy-v0.48.0) (2026-12-13)


### Features

* **tools:** worklists, a key/value log agents keep per job ([#329](https://github.com/imsid/mashpy/issues/329)) ([7f8adf8](https://github.com/imsid/mashpy/commit/7f8adf880cc5dea01aaaf26735b6e4405f53e90d))


### Bug Fixes

* **cli:** print the REPL in the terminal's own color ([#332](https://github.com/imsid/mashpy/issues/332)) ([0bef349](https://github.com/imsid/mashpy/commit/0bef3490fae1191c192b5d19421be75c90f84fbe))
* **runtime:** retry an empty final reply once, then fail the request ([#330](https://github.com/imsid/mashpy/issues/330)) ([3fc682c](https://github.com/imsid/mashpy/commit/3fc682cc8290b38a06409dd00a5b02fcd956e9b4))

## [0.47.0](https://github.com/imsid/mashpy/compare/mashpy-v0.46.0...mashpy-v0.47.0) (2026-12-13)


### Features

* **cli:** the REPL shows workflow reports as they come ([#325](https://github.com/imsid/mashpy/issues/325)) ([dfbdb8e](https://github.com/imsid/mashpy/commit/dfbdb8ea3c8e46d57d7209c24076ca82f338b391))
* **cli:** the REPL's input sits in a box at the bottom ([#326](https://github.com/imsid/mashpy/issues/326)) ([24e3d99](https://github.com/imsid/mashpy/commit/24e3d99c03d77a95de6ec948c686e946d62b7d3b))
* **sandbox:** sandbox providers beyond Docker ([73e0f95](https://github.com/imsid/mashpy/commit/73e0f952697f292c3bf5bfc6975c9d66607e84e9))

## [0.46.0](https://github.com/imsid/mashpy/compare/mashpy-v0.45.0...mashpy-v0.46.0) (2026-12-06)


### ⚠ BREAKING CHANGES

* **companion:** one cached routing call and a built-in workflow manager ([#323](https://github.com/imsid/mashpy/issues/323))
* **workflows:** cron schedules replace run ticks ([#321](https://github.com/imsid/mashpy/issues/321))

### Features

* **cli:** the app makes and lists the sessions the CLI starts and resumes ([#324](https://github.com/imsid/mashpy/issues/324)) ([f97ae26](https://github.com/imsid/mashpy/commit/f97ae26f4e3813061264c70f736ec1befc2eb7ab))
* **companion:** one cached routing call and a built-in workflow manager ([#323](https://github.com/imsid/mashpy/issues/323)) ([909a136](https://github.com/imsid/mashpy/commit/909a1360c996fa8f2371f4f3a1f4c0cd9034d1a6))
* **workflows:** cron schedules replace run ticks ([#321](https://github.com/imsid/mashpy/issues/321)) ([30be7b9](https://github.com/imsid/mashpy/commit/30be7b93a3834b47792be57b15ecd875b42971e7))


### Bug Fixes

* **docs:** landing page sidebar, nav order, and home page cleanup ([#317](https://github.com/imsid/mashpy/issues/317)) ([75fcaca](https://github.com/imsid/mashpy/commit/75fcacab025d580946d25eaa947a346256fac6c7))


### Documentation

* **course:** clearer lesson 1 setup and flow ([#319](https://github.com/imsid/mashpy/issues/319)) ([b1f533d](https://github.com/imsid/mashpy/commit/b1f533d2034f6cdc78f746eccc0b2257ca4ae57b))

## [0.45.0](https://github.com/imsid/mashpy/compare/mashpy-v0.44.0...mashpy-v0.45.0) (2026-12-04)


### ⚠ BREAKING CHANGES

* **workflows:** scheduled, composed workflow runs that report back ([#312](https://github.com/imsid/mashpy/issues/312))

### Features

* **companion:** route an event to a named agent without classifying it ([#314](https://github.com/imsid/mashpy/issues/314)) ([741c86b](https://github.com/imsid/mashpy/commit/741c86b5aa4534e8e3eee47e37e382352e205fef))
* **workflows:** scheduled, composed workflow runs that report back ([#312](https://github.com/imsid/mashpy/issues/312)) ([71846a7](https://github.com/imsid/mashpy/commit/71846a7b626146640a67b637925c710a0b6b63ce))


### Bug Fixes

* **docs:** deploy Pages from its own job so it never races the upload ([#315](https://github.com/imsid/mashpy/issues/315)) ([26158f7](https://github.com/imsid/mashpy/commit/26158f78bfa9b2906a615c59fe5e1be3425dad18))
* **runtime:** ask each step's approval, and add the agent harness course ([#316](https://github.com/imsid/mashpy/issues/316)) ([b7325c4](https://github.com/imsid/mashpy/commit/b7325c43f54cab34a91ff2a767623ea39238f671))

## [0.44.0](https://github.com/imsid/mashpy/compare/mashpy-v0.43.0...mashpy-v0.44.0) (2026-11-30)


### ⚠ BREAKING CHANGES

* **board:** board observability in the API, CLI and admin UI ([#311](https://github.com/imsid/mashpy/issues/311))

### Features

* **board:** board observability in the API, CLI and admin UI ([#311](https://github.com/imsid/mashpy/issues/311)) ([7e5997e](https://github.com/imsid/mashpy/commit/7e5997e10d9323ba89473f67c9cc082fc604fbc6))


### Documentation

* merge brief into architecture overview, drop sdk-reference, tidy nav ([#309](https://github.com/imsid/mashpy/issues/309)) ([1f2c258](https://github.com/imsid/mashpy/commit/1f2c258ac83c84098c03f5937824441c6cfb2130))

## [0.43.0](https://github.com/imsid/mashpy/compare/mashpy-v0.42.1...mashpy-v0.43.0) (2026-11-29)


### ⚠ BREAKING CHANGES

* **runtime:** make the host the unit of deploy ([#307](https://github.com/imsid/mashpy/issues/307))

### Refactors

* **runtime:** make the host the unit of deploy ([#307](https://github.com/imsid/mashpy/issues/307)) ([1032eea](https://github.com/imsid/mashpy/commit/1032eea01b0bf9e1475dbd7f0a5cb12d3e5ee8a6))

## [0.42.1](https://github.com/imsid/mashpy/compare/mashpy-v0.42.0...mashpy-v0.42.1) (2026-11-29)


### Bug Fixes

* **companion:** size board entries by their text, summarize after the turn, name the routed agent in the CLI ([#306](https://github.com/imsid/mashpy/issues/306)) ([ffb8559](https://github.com/imsid/mashpy/commit/ffb8559845de1569d8be662f8430089117ecc56e))


### Documentation

* restructure the blog around the current architecture ([#304](https://github.com/imsid/mashpy/issues/304)) ([ccabf66](https://github.com/imsid/mashpy/commit/ccabf6683022296bcea7ab0dcac88bd0c391c5d0))

## [0.42.0](https://github.com/imsid/mashpy/compare/mashpy-v0.41.0...mashpy-v0.42.0) (2026-11-28)


### ⚠ BREAKING CHANGES

* **runtime:** drop RunSubAgents and per-agent history ([#303](https://github.com/imsid/mashpy/issues/303))
* **companion:** classifier routing over a shared conversation board, the event log as the request's state ([#300](https://github.com/imsid/mashpy/issues/300))

### Features

* **companion:** classifier routing over a shared conversation board, the event log as the request's state ([#300](https://github.com/imsid/mashpy/issues/300)) ([4a4f900](https://github.com/imsid/mashpy/commit/4a4f900135a8828d35e33865cbd89830c0b9b616))


### Refactors

* **runtime:** drop RunSubAgents and per-agent history ([#303](https://github.com/imsid/mashpy/issues/303)) ([cd3e047](https://github.com/imsid/mashpy/commit/cd3e04718fac91174c6e7657c1b99159a391b7cd))

## [0.41.0](https://github.com/imsid/mashpy/compare/mashpy-v0.40.1...mashpy-v0.41.0) (2026-11-25)


### Features

* **runtime:** tools read the event's session id inside subagents ([#295](https://github.com/imsid/mashpy/issues/295)) ([167d9b1](https://github.com/imsid/mashpy/commit/167d9b1e46413383608bb26094ebf885c360a6fd))


### Bug Fixes

* **runtime:** a failed request leaves a turn, so "try again" retries it ([#299](https://github.com/imsid/mashpy/issues/299)) ([bb3012b](https://github.com/imsid/mashpy/commit/bb3012bdfa9e50add2a3d03c536a9621956c2773))
* **runtime:** retry Gemini malformed_response instead of failing the request ([#298](https://github.com/imsid/mashpy/issues/298)) ([e4a7a16](https://github.com/imsid/mashpy/commit/e4a7a1630f3eae7c259dbdb43544cb3d9c1e1149))


### Documentation

* move the SDK reference out of CLAUDE.md into docs/sdk-reference.md ([#293](https://github.com/imsid/mashpy/issues/293)) ([ac016f4](https://github.com/imsid/mashpy/commit/ac016f40e08181ce3f8e7b712b63473a79c1badc))

## [0.40.1](https://github.com/imsid/mashpy/compare/mashpy-v0.40.0...mashpy-v0.40.1) (2026-11-22)


### Bug Fixes

* **runtime:** a stream waits for appends before its first read ([#291](https://github.com/imsid/mashpy/issues/291)) ([ab85d72](https://github.com/imsid/mashpy/commit/ab85d7292b591ea307a2e0708ff27403c7077e90))


### Documentation

* docs index and PyPI description match the agentic applications pitch ([#290](https://github.com/imsid/mashpy/issues/290)) ([6449726](https://github.com/imsid/mashpy/commit/64497262910ee87de3a44874c33f9057f609b2ee))
* product brief and README pitch agentic applications ([#287](https://github.com/imsid/mashpy/issues/287)) ([77efd8f](https://github.com/imsid/mashpy/commit/77efd8f907d037ecccf1d51cc7950d652138ae79))
* site description and brief link match the agentic applications pitch ([#289](https://github.com/imsid/mashpy/issues/289)) ([829547c](https://github.com/imsid/mashpy/commit/829547cd50eb355da5d518286c173010c3d47401))

## [0.40.0](https://github.com/imsid/mashpy/compare/mashpy-v0.39.2...mashpy-v0.40.0) (2026-11-21)


### ⚠ BREAKING CHANGES

* request lifecycle v2: sessions, events and policies ([#285](https://github.com/imsid/mashpy/issues/285))

### Features

* request lifecycle v2: sessions, events and policies ([#285](https://github.com/imsid/mashpy/issues/285)) ([a68224e](https://github.com/imsid/mashpy/commit/a68224ec18bd4dbddc364eb9eed3d93cc6e1dabf))

## [0.39.2](https://github.com/imsid/mashpy/compare/mashpy-v0.39.1...mashpy-v0.39.2) (2026-11-15)


### Bug Fixes

* **cli:** /usage and the status bar count subagent runs ([#283](https://github.com/imsid/mashpy/issues/283)) ([7ea16ff](https://github.com/imsid/mashpy/commit/7ea16ff5fcda8cd79276c177d360a0429e192bf9))

## [0.39.1](https://github.com/imsid/mashpy/compare/mashpy-v0.39.0...mashpy-v0.39.1) (2026-11-15)


### Bug Fixes

* **cli:** clean streaming, Markdown spacing, /tools and ledger leaks ([#281](https://github.com/imsid/mashpy/issues/281)) ([2ad621e](https://github.com/imsid/mashpy/commit/2ad621e14a8e79553c63e7e39130ce49892bf7fb))

## [0.39.0](https://github.com/imsid/mashpy/compare/mashpy-v0.38.1...mashpy-v0.39.0) (2026-11-15)


### ⚠ BREAKING CHANGES

* **cli:** redesign the terminal client and add the App kit ([#279](https://github.com/imsid/mashpy/issues/279))

### Features

* **cli:** redesign the terminal client and add the App kit ([#279](https://github.com/imsid/mashpy/issues/279)) ([4911707](https://github.com/imsid/mashpy/commit/4911707e18f63a471d0b317e65a5cae6231413ce))

## [0.38.1](https://github.com/imsid/mashpy/compare/mashpy-v0.38.0...mashpy-v0.38.1) (2026-11-14)


### Bug Fixes

* **sandbox:** leave bind mounts alone when handing a folder over ([#278](https://github.com/imsid/mashpy/issues/278)) ([d0aa5b2](https://github.com/imsid/mashpy/commit/d0aa5b2fcf95a6aa2cb0ef7fe054d2ec46ba972f))


### Documentation

* show the host, companion and subagents in the architecture diagram ([#276](https://github.com/imsid/mashpy/issues/276)) ([e1c1916](https://github.com/imsid/mashpy/commit/e1c1916cebc96d9245521ae21ae1205cddaf5395))

## [0.38.0](https://github.com/imsid/mashpy/compare/mashpy-v0.37.0...mashpy-v0.38.0) (2026-11-09)


### ⚠ BREAKING CHANGES

* **runtime:** the companion relays its children's interactions to the user ([#274](https://github.com/imsid/mashpy/issues/274))

### Features

* **runtime:** the companion relays its children's interactions to the user ([#274](https://github.com/imsid/mashpy/issues/274)) ([10e6b90](https://github.com/imsid/mashpy/commit/10e6b903dd085abe62ef005b9975c1af768e5a27))

## [0.37.0](https://github.com/imsid/mashpy/compare/mashpy-v0.36.0...mashpy-v0.37.0) (2026-11-09)


### ⚠ BREAKING CHANGES

* **host:** hosts are agents and workflows, routed by the companion ([#272](https://github.com/imsid/mashpy/issues/272))
* **runtime:** companion router MVP: per-child sessions, ledger, RunWorkflow, agent log tools ([#271](https://github.com/imsid/mashpy/issues/271))

### Features

* **host:** hosts are agents and workflows, routed by the companion ([#272](https://github.com/imsid/mashpy/issues/272)) ([2e9e5ca](https://github.com/imsid/mashpy/commit/2e9e5ca7d00a5db45054a121c2774dc08894ebe5))
* **runtime:** companion router MVP: per-child sessions, ledger, RunWorkflow, agent log tools ([#271](https://github.com/imsid/mashpy/issues/271)) ([6a7608e](https://github.com/imsid/mashpy/commit/6a7608e3d7e3d1a7ee2e3e4bae165f23496d5ab9))

## [0.36.0](https://github.com/imsid/mashpy/compare/mashpy-v0.35.0...mashpy-v0.36.0) (2026-11-08)


### ⚠ BREAKING CHANGES

* **runtime:** no per-request state on the LLM provider; bounded per-agent session list ([#270](https://github.com/imsid/mashpy/issues/270))
* **runtime:** bounded trace, session and history reads; tools built once; running cap ([#269](https://github.com/imsid/mashpy/issues/269))
* **storage:** bound Postgres connections, cheapen event and checkpoint writes, add retention ([#267](https://github.com/imsid/mashpy/issues/267))

### Bug Fixes

* **runtime:** no per-request state on the LLM provider; bounded per-agent session list ([#270](https://github.com/imsid/mashpy/issues/270)) ([e7b557b](https://github.com/imsid/mashpy/commit/e7b557bde2b6e07db4fe45023c7ee6e3caf711d0))


### Performance

* **runtime:** bounded trace, session and history reads; tools built once; running cap ([#269](https://github.com/imsid/mashpy/issues/269)) ([55cb0d4](https://github.com/imsid/mashpy/commit/55cb0d49188c973d74d4fb0a6ccf3b88407f79d7))
* **storage:** bound Postgres connections, cheapen event and checkpoint writes, add retention ([#267](https://github.com/imsid/mashpy/issues/267)) ([5fa7455](https://github.com/imsid/mashpy/commit/5fa7455b08edd017b30e7e09224c74555916ca4f))

## [0.35.0](https://github.com/imsid/mashpy/compare/mashpy-v0.34.0...mashpy-v0.35.0) (2026-11-08)


### ⚠ BREAKING CHANGES

* **sandbox:** give each agent its own uid and stream link bodies ([#265](https://github.com/imsid/mashpy/issues/265))
* **api:** close the host-side High and Medium security items ([#264](https://github.com/imsid/mashpy/issues/264))
* **runtime:** stop MCP calls and sync CodeSteps from blocking the event loop ([#263](https://github.com/imsid/mashpy/issues/263))
* **runtime:** check who owns a request, a session and a composition ([#262](https://github.com/imsid/mashpy/issues/262))
* **sandbox:** give each user's sandbox a network of its own ([#261](https://github.com/imsid/mashpy/issues/261))
* **api:** close the security blockers from the production readiness review ([#260](https://github.com/imsid/mashpy/issues/260))

### Features

* **sandbox:** give each user's sandbox a network of its own ([#261](https://github.com/imsid/mashpy/issues/261)) ([ac215c8](https://github.com/imsid/mashpy/commit/ac215c8d9e1ef8172765605e173dd7dfefd2034a))


### Bug Fixes

* **api:** close the host-side High and Medium security items ([#264](https://github.com/imsid/mashpy/issues/264)) ([fc8d421](https://github.com/imsid/mashpy/commit/fc8d42182d3ccd3864ecd37e0086493dae627aa3))
* **api:** close the security blockers from the production readiness review ([#260](https://github.com/imsid/mashpy/issues/260)) ([fc07af6](https://github.com/imsid/mashpy/commit/fc07af681a6b61bbe9d396367d0dd077efde0ca1))
* **runtime:** check who owns a request, a session and a composition ([#262](https://github.com/imsid/mashpy/issues/262)) ([5344893](https://github.com/imsid/mashpy/commit/53448939d25cbedd085b601ed539c703c61856ce))
* **runtime:** stop MCP calls and sync CodeSteps from blocking the event loop ([#263](https://github.com/imsid/mashpy/issues/263)) ([e482c60](https://github.com/imsid/mashpy/commit/e482c60742255524ea3bdb66a841ddfee4433264))
* **sandbox:** give each agent its own uid and stream link bodies ([#265](https://github.com/imsid/mashpy/issues/265)) ([a17a589](https://github.com/imsid/mashpy/commit/a17a5892f5b10f2e546caebbb15651cf76850844))

## [0.34.0](https://github.com/imsid/mashpy/compare/mashpy-v0.33.0...mashpy-v0.34.0) (2026-11-02)


### ⚠ BREAKING CHANGES

* **runtime:** run requests and workflow runs without DBOS ([#258](https://github.com/imsid/mashpy/issues/258))
* **otel:** name runtime events after OpenTelemetry spans and export them over OTLP ([#256](https://github.com/imsid/mashpy/issues/256))

### Features

* **otel:** name runtime events after OpenTelemetry spans and export them over OTLP ([#256](https://github.com/imsid/mashpy/issues/256)) ([ab36a81](https://github.com/imsid/mashpy/commit/ab36a8182340a6d79ff6f399e0793353031441b2))
* **runtime:** run requests and workflow runs without DBOS ([#258](https://github.com/imsid/mashpy/issues/258)) ([baef8e7](https://github.com/imsid/mashpy/commit/baef8e745466e3c2c87a9df2ddd212e9e7e5baa5))

## [0.33.0](https://github.com/imsid/mashpy/compare/mashpy-v0.32.0...mashpy-v0.33.0) (2026-10-31)


### ⚠ BREAKING CHANGES

* **runtime:** run requests in the background and split work with RunSubAgents ([#254](https://github.com/imsid/mashpy/issues/254))

### Features

* **runtime:** run requests in the background and split work with RunSubAgents ([#254](https://github.com/imsid/mashpy/issues/254)) ([4a58d6b](https://github.com/imsid/mashpy/commit/4a58d6bd7b24bddc81d2993eb3f5d51722a8cc8b))

## [0.32.0](https://github.com/imsid/mashpy/compare/mashpy-v0.31.0...mashpy-v0.32.0) (2026-10-29)


### Features

* **browser:** give agents a per-user browser driven through Playwright MCP ([#253](https://github.com/imsid/mashpy/issues/253)) ([b5fb875](https://github.com/imsid/mashpy/commit/b5fb87557aa2ca571cce9a93fdfeef48425b0d8b))


### Bug Fixes

* **sandbox:** replace a user's sandbox made from another image ([#251](https://github.com/imsid/mashpy/issues/251)) ([6b58c6d](https://github.com/imsid/mashpy/commit/6b58c6d20288bc8816a296ac66a9fbdfb7a43805))

## [0.31.0](https://github.com/imsid/mashpy/compare/mashpy-v0.30.0...mashpy-v0.31.0) (2026-10-27)


### ⚠ BREAKING CHANGES

* **sandbox:** let agents read and change sandbox files reliably ([#249](https://github.com/imsid/mashpy/issues/249))

### Features

* **sandbox:** let agents read and change sandbox files reliably ([#249](https://github.com/imsid/mashpy/issues/249)) ([2d38eca](https://github.com/imsid/mashpy/commit/2d38eca6f1e55a87ed51c17a5f48016ad0564f7f))

## [0.30.0](https://github.com/imsid/mashpy/compare/mashpy-v0.29.0...mashpy-v0.30.0) (2026-10-26)


### Features

* **sandbox:** let a spec pass its own code variables with sandbox_env() ([#247](https://github.com/imsid/mashpy/issues/247)) ([8819bd6](https://github.com/imsid/mashpy/commit/8819bd631e1f618c23917694be63d279419d5449))

## [0.29.0](https://github.com/imsid/mashpy/compare/mashpy-v0.28.0...mashpy-v0.29.0) (2026-10-25)


### ⚠ BREAKING CHANGES

* confine sandbox file tools to declared roots; fix step durations, CLI thinking and agent env ([#243](https://github.com/imsid/mashpy/issues/243))

### Features

* confine sandbox file tools to declared roots; fix step durations, CLI thinking and agent env ([#243](https://github.com/imsid/mashpy/issues/243)) ([3a458ec](https://github.com/imsid/mashpy/commit/3a458ec0df11ac6c5ac7e66163fc8e1e62348e48))


### Bug Fixes

* **runtime:** keep an agent's recovered requests in its own process ([#246](https://github.com/imsid/mashpy/issues/246)) ([1086b4f](https://github.com/imsid/mashpy/commit/1086b4f16084a3cfec1be4dbeec63a6005c6262a))

## [0.28.0](https://github.com/imsid/mashpy/compare/mashpy-v0.27.0...mashpy-v0.28.0) (2026-10-25)


### Features

* **runtime:** let an agent opt out of the sandbox tools ([#241](https://github.com/imsid/mashpy/issues/241)) ([c6bdd0b](https://github.com/imsid/mashpy/commit/c6bdd0b023c8d10412d21dacbd980e393252453c))

## [0.27.0](https://github.com/imsid/mashpy/compare/mashpy-v0.26.0...mashpy-v0.27.0) (2026-10-25)


### Features

* **sandbox:** run_code, sandbox_put and sandbox_get on Mash's sandbox image, with user links ([#238](https://github.com/imsid/mashpy/issues/238)) ([7b98efa](https://github.com/imsid/mashpy/commit/7b98efa1c1d9b1d5fc140cd83c35c7fe4957fd32))

## [0.26.0](https://github.com/imsid/mashpy/compare/mashpy-v0.25.0...mashpy-v0.26.0) (2026-10-24)


### Features

* **runtime:** run agents as host subprocesses with a sandbox per user ([#236](https://github.com/imsid/mashpy/issues/236)) ([23e51bd](https://github.com/imsid/mashpy/commit/23e51bd887060f8fefa2db0f421736a40a426dae))

## [0.25.0](https://github.com/imsid/mashpy/compare/mashpy-v0.24.0...mashpy-v0.25.0) (2026-10-19)


### Features

* **runtime:** namespace agent computers per deployment ([#233](https://github.com/imsid/mashpy/issues/233)) ([a2cf5a2](https://github.com/imsid/mashpy/commit/a2cf5a2dc0c8940aba50192a509d7bebcd1ff722))


### Bug Fixes

* **runtime:** deliver interaction responses with DBOS.send_async ([#232](https://github.com/imsid/mashpy/issues/232)) ([f031454](https://github.com/imsid/mashpy/commit/f03145484a51ba0c37702991a9b3e34a12d097c8))

## [0.24.0](https://github.com/imsid/mashpy/compare/mashpy-v0.23.2...mashpy-v0.24.0) (2026-10-18)


### Features

* **cortex:** cortex api and docs ([#228](https://github.com/imsid/mashpy/issues/228)) ([c8b9408](https://github.com/imsid/mashpy/commit/c8b94083ca0d4429f5ea1f449752934087d76164))
* **cortex:** cortex store and reads on agent computers ([#226](https://github.com/imsid/mashpy/issues/226)) ([6aaf652](https://github.com/imsid/mashpy/commit/6aaf65252003e03a52442037e15c956115faa4d9))
* **cortex:** cortex-agent and the cortex-build workflow ([#227](https://github.com/imsid/mashpy/issues/227)) ([1160ea8](https://github.com/imsid/mashpy/commit/1160ea8e1f5c615cba201732033ee807be52da11))
* **pilot:** run pilot on agent computers ([#231](https://github.com/imsid/mashpy/issues/231)) ([b6b4a85](https://github.com/imsid/mashpy/commit/b6b4a85018896321ab5b92f6b84d548c254eb147))
* **runtime:** bind mounts for agent computers ([#229](https://github.com/imsid/mashpy/issues/229)) ([9c7da53](https://github.com/imsid/mashpy/commit/9c7da53072b91983e08bb7c90b39e2b0b0d77e97))
* **runtime:** docker computer provider and mash computer commands ([#218](https://github.com/imsid/mashpy/issues/218)) ([b25ce37](https://github.com/imsid/mashpy/commit/b25ce376dad3c02e32d18f98564f86acf8334a6e))
* **runtime:** file memory on the agent's computer ([#220](https://github.com/imsid/mashpy/issues/220)) ([6c069bb](https://github.com/imsid/mashpy/commit/6c069bbea61ca1caaa89ef9e85b130eebc5073f7))
* **runtime:** give every agent on a computer a bash tool ([#223](https://github.com/imsid/mashpy/issues/223)) ([03c4c5d](https://github.com/imsid/mashpy/commit/03c4c5dcb7fe70043730b9f6629774c0305d060f))
* **runtime:** h2a 0.4.0 request fields, idempotent submit, and auth ([#215](https://github.com/imsid/mashpy/issues/215)) ([bba6a63](https://github.com/imsid/mashpy/commit/bba6a6336b1a107879ad4aae3cbbce0e3e9774cb))
* **runtime:** h2a 0.5.0 user_id on requests ([#225](https://github.com/imsid/mashpy/issues/225)) ([e524952](https://github.com/imsid/mashpy/commit/e5249520311120d1583b49037c9c3d6be809741f))
* **runtime:** mash agent serve and the host H2A relay ([#217](https://github.com/imsid/mashpy/issues/217)) ([a2f4279](https://github.com/imsid/mashpy/commit/a2f4279a5b68e70c714877eca540383b00289c61))
* **runtime:** route subagents, workflow steps and host routes over H2A ([#216](https://github.com/imsid/mashpy/issues/216)) ([8ca03e0](https://github.com/imsid/mashpy/commit/8ca03e078c90e4fe444c45f37509dc5615639479))
* **runtime:** run every agent on its computer; remove in-process execution ([#219](https://github.com/imsid/mashpy/issues/219)) ([f906fe5](https://github.com/imsid/mashpy/commit/f906fe564d051e2ac57c554fd7e0b1d4946a66f2))
* **runtime:** set a DBOS executor id per process ([#213](https://github.com/imsid/mashpy/issues/213)) ([a33190a](https://github.com/imsid/mashpy/commit/a33190a39a7ef234f15c9d6285ec22f9bc00eb4c))
* **tools:** run bash as the agent user with a clean environment ([#214](https://github.com/imsid/mashpy/issues/214)) ([1a2ca05](https://github.com/imsid/mashpy/commit/1a2ca050c19f423c02fe6814e1b9f32c181ad303))


### Documentation

* agent computers ([#221](https://github.com/imsid/mashpy/issues/221)) ([a2a1273](https://github.com/imsid/mashpy/commit/a2a1273af9475a151d9f8299b74c001c379d3c04))


### Refactors

* **masher:** remove the trace workflows ([#230](https://github.com/imsid/mashpy/issues/230)) ([b529bca](https://github.com/imsid/mashpy/commit/b529bca4368793f2128add08be90dfea02e89555))
* **runtime:** remove per-agent file memory ([#224](https://github.com/imsid/mashpy/issues/224)) ([a2b7ace](https://github.com/imsid/mashpy/commit/a2b7acee8d3e4c1fa3325c40b0ee4cc50e2df8c9))

## [0.23.2](https://github.com/imsid/mashpy/compare/mashpy-v0.23.1...mashpy-v0.23.2) (2026-10-11)


### Bug Fixes

* **masher:** drop maxItems from GeneratedEval.dataset_rows ([#211](https://github.com/imsid/mashpy/issues/211)) ([34b4a70](https://github.com/imsid/mashpy/commit/34b4a70c7ee331d257f3063384c340b52e0271d1))

## [0.23.1](https://github.com/imsid/mashpy/compare/mashpy-v0.23.0...mashpy-v0.23.1) (2026-10-05)


### Bug Fixes

* **runtime:** forward structured_output and metadata in AgentServer submit ([#207](https://github.com/imsid/mashpy/issues/207)) ([4aa94b9](https://github.com/imsid/mashpy/commit/4aa94b901e9a96b3035950b0e127dd734e59d334))
* **runtime:** keep one trace_id when request.start is replayed ([#205](https://github.com/imsid/mashpy/issues/205)) ([5af614d](https://github.com/imsid/mashpy/commit/5af614daf0b0a0d72119405d7682179382764d40))
* **runtime:** make turn.persist idempotent on replay ([#204](https://github.com/imsid/mashpy/issues/204)) ([0b860b3](https://github.com/imsid/mashpy/commit/0b860b33a24f46327c77a18959afd2b7a495a128))
* **runtime:** publish timed_out and cancelled on request.interaction.ack ([#208](https://github.com/imsid/mashpy/issues/208)) ([419c775](https://github.com/imsid/mashpy/commit/419c7756ca98418a42f5d739d63b44486856abb1))
* **runtime:** serve status, resume, cancel, and rerun on AgentServer ([#206](https://github.com/imsid/mashpy/issues/206)) ([7ee6996](https://github.com/imsid/mashpy/commit/7ee6996407bb9cdbec2171254d20f8cdc66439ab))


### Documentation

* add interactive agent loop and H2A envelope walkthroughs ([#196](https://github.com/imsid/mashpy/issues/196)) ([d1ea556](https://github.com/imsid/mashpy/commit/d1ea55613f06f06bcdff7e3a54148571e79a6209))
* **rfc:** sync H2A RFC with the runtime (v0.3.0) ([#197](https://github.com/imsid/mashpy/issues/197)) ([134b675](https://github.com/imsid/mashpy/commit/134b67541be735f0bf72a1e677fd9a6cf6639e2f))

## [0.23.0](https://github.com/imsid/mashpy/compare/mashpy-v0.22.1...mashpy-v0.23.0) (2026-10-04)


### Features

* **admin:** show original thought summaries with Mushy ([#194](https://github.com/imsid/mashpy/issues/194)) ([2b69f87](https://github.com/imsid/mashpy/commit/2b69f87d08cbf788d89f4fdedf2a2f4513d4381e))

## [0.22.1](https://github.com/imsid/mashpy/compare/mashpy-v0.22.0...mashpy-v0.22.1) (2026-09-20)


### Bug Fixes

* **workflows:** durable runner identity, DBOS 3, honest resume, max_steps ([#189](https://github.com/imsid/mashpy/issues/189)) ([bf03d4c](https://github.com/imsid/mashpy/commit/bf03d4c5c6cc1762cfb6c25536f6efcd8a1a0cbc))
* **workflows:** keep a failed agent step's request id ([#191](https://github.com/imsid/mashpy/issues/191)) ([298289b](https://github.com/imsid/mashpy/commit/298289b626fba81d4add986c4492dbd5ecb2707e))


### Performance

* **runtime:** bound tool-call admission, not just execution ([#192](https://github.com/imsid/mashpy/issues/192)) ([d4f803c](https://github.com/imsid/mashpy/commit/d4f803c92adc936c8c977f6ef55e0db59b8057c3))


### Documentation

* **llm:** correct Gemini provider docs for the Interactions API ([#183](https://github.com/imsid/mashpy/issues/183)) ([55f8560](https://github.com/imsid/mashpy/commit/55f856038b1b3793b4a6b8fadfabc910e6de579e))

## [0.22.0](https://github.com/imsid/mashpy/compare/mashpy-v0.21.1...mashpy-v0.22.0) (2026-09-06)


### Features

* **admin:** measured bar chart and a stacked trace conversation ([#179](https://github.com/imsid/mashpy/issues/179)) ([5ec3b19](https://github.com/imsid/mashpy/commit/5ec3b19814ee6c289761a00b1a141e5da2d86895))
* **admin:** mobile shell and responsive layout primitives ([#177](https://github.com/imsid/mashpy/issues/177)) ([e84ae10](https://github.com/imsid/mashpy/commit/e84ae104de9a36373db03504f3372be3cf8ab8d0))
* **admin:** move route layout onto the responsive primitives ([#181](https://github.com/imsid/mashpy/issues/181)) ([4dc1aed](https://github.com/imsid/mashpy/commit/4dc1aed352ec7a110d2d63c4428621655e0106fa))

## [0.21.1](https://github.com/imsid/mashpy/compare/mashpy-v0.21.0...mashpy-v0.21.1) (2026-08-17)


### Bug Fixes

* **runtime:** close request streams reliably — terminal dedupe, atomic reads, recorded lifecycle state ([#175](https://github.com/imsid/mashpy/issues/175)) ([43e856a](https://github.com/imsid/mashpy/commit/43e856a6e9725e144d041c19bf4cfe9754540371))

## [0.21.0](https://github.com/imsid/mashpy/compare/mashpy-v0.20.0...mashpy-v0.21.0) (2026-07-30)


### Features

* **runtime:** agent request cancel, resume, and rerun ([#171](https://github.com/imsid/mashpy/issues/171)) ([f900d98](https://github.com/imsid/mashpy/commit/f900d983a3b64c74b3f74d9af71acdab1a552860))


### Bug Fixes

* **gemini:** replay the thought signature that validates a tool exchange ([#174](https://github.com/imsid/mashpy/issues/174)) ([a7e2cab](https://github.com/imsid/mashpy/commit/a7e2cabb2d5143079eba7abcf4ec34b602a2a335))


### Documentation

* **pilot:** move Pilot README to src/pilot, fix stale keys ([#169](https://github.com/imsid/mashpy/issues/169)) ([8ef404d](https://github.com/imsid/mashpy/commit/8ef404dd8a814ce0a4de3e6f76f0a00874053a0f))

## [0.20.0](https://github.com/imsid/mashpy/compare/mashpy-v0.19.0...mashpy-v0.20.0) (2026-07-27)


### Features

* **pilot:** gemini primary + Gemma subagents, changelog workflow, and OSS/workflow fixes ([#165](https://github.com/imsid/mashpy/issues/165)) ([ab77c52](https://github.com/imsid/mashpy/commit/ab77c5202cfeb179f9ad70898259e35af5b209d6))

## [0.19.0](https://github.com/imsid/mashpy/compare/mashpy-v0.18.1...mashpy-v0.19.0) (2026-07-26)


### ⚠ BREAKING CHANGES

* **runtime:** rename AgentPool to Pool, workflow-only deploys, top-level exports, CLI parity ([#159](https://github.com/imsid/mashpy/issues/159))

### Features

* **runtime:** rename AgentPool to Pool, workflow-only deploys, top-level exports, CLI parity ([#159](https://github.com/imsid/mashpy/issues/159)) ([c52c3e3](https://github.com/imsid/mashpy/commit/c52c3e31d27dc7fd709913cca2993e024c49ddc2))


### Documentation

* **blog:** positioning post, product-brief rewrite, workflow-only shape ([#161](https://github.com/imsid/mashpy/issues/161)) ([e9a55de](https://github.com/imsid/mashpy/commit/e9a55deac7930a981a502e4c475f7e8343e4a946))
* reframe README, docs index, CLAUDE.md, and PyPI tagline around the workflow runtime ([#163](https://github.com/imsid/mashpy/issues/163)) ([edbbb3d](https://github.com/imsid/mashpy/commit/edbbb3d403448c83e6aabfd8a9ecb1905988509e))
* update docs and gitignore design docs ([#164](https://github.com/imsid/mashpy/issues/164)) ([dff17c4](https://github.com/imsid/mashpy/commit/dff17c4299bd94cb8403279d520bf64423e78ef6))


### Refactors

* **api:** remove enable_observability flag; observability always on ([#158](https://github.com/imsid/mashpy/issues/158)) ([44ca48d](https://github.com/imsid/mashpy/commit/44ca48d9ac92e5a3828f97daca62ec04dd0d04f7))
* **pilot:** align pilot and its skills with the workflow-runtime design ([#162](https://github.com/imsid/mashpy/issues/162)) ([dc3c819](https://github.com/imsid/mashpy/commit/dc3c8194c7f6b60d020b79d6f659bd6af4d0f17a))
* **runtime:** remove global event waiter and telemetry stream endpoint ([#156](https://github.com/imsid/mashpy/issues/156)) ([689f71c](https://github.com/imsid/mashpy/commit/689f71c3adfeab03420a93ab6664e75cc9a76283))

## [0.18.1](https://github.com/imsid/mashpy/compare/mashpy-v0.18.0...mashpy-v0.18.1) (2026-07-14)


### Bug Fixes

* **mcp:** surface MCP isError as a failed tool result ([#155](https://github.com/imsid/mashpy/issues/155)) ([2131af2](https://github.com/imsid/mashpy/commit/2131af2e298e0c5c728426359f6b3f3df8800fc7))
* **runtime:** surface truncated tool call on max_tokens as a failed request ([#152](https://github.com/imsid/mashpy/issues/152)) ([4229006](https://github.com/imsid/mashpy/commit/422900614e40f53f07a3009623ab265e911f813d))

## [0.18.0](https://github.com/imsid/mashpy/compare/mashpy-v0.17.0...mashpy-v0.18.0) (2026-07-12)


### Features

* **runtime:** pass caller metadata on submit and expose it to tools ([#149](https://github.com/imsid/mashpy/issues/149)) ([41ef310](https://github.com/imsid/mashpy/commit/41ef310b281ed19681b43d33c0e9e37e398c3a45))

## [0.17.0](https://github.com/imsid/mashpy/compare/mashpy-v0.16.1...mashpy-v0.17.0) (2026-07-11)


### ⚠ BREAKING CHANGES

* **workflows:** remove WorkflowStrategy; every workflow is a step pipeline ([#145](https://github.com/imsid/mashpy/issues/145))

### Features

* **eval:** run eval scoring as a standard workflow ([#142](https://github.com/imsid/mashpy/issues/142)) ([2b48e72](https://github.com/imsid/mashpy/commit/2b48e72f8be367d7b96e2fb46aad317b01eefea0))
* **pilot:** split build-mash-agent into agent, workflow, and host skills ([#144](https://github.com/imsid/mashpy/issues/144)) ([db69455](https://github.com/imsid/mashpy/commit/db69455172f067658691ab74823c8fc97513cb12))
* **runtime:** inject caller-supplied per-request context into the system prompt ([#137](https://github.com/imsid/mashpy/issues/137)) ([cb41fe8](https://github.com/imsid/mashpy/commit/cb41fe866a44b8979c460ef52604d1945805774f))
* **telemetry:** trace status in the traces list and Sessions tab ([#143](https://github.com/imsid/mashpy/issues/143)) ([1f4d526](https://github.com/imsid/mashpy/commit/1f4d52628ac7ba39bf29097dac633c78e809b6e8))
* **workflows:** durable, observable step pipelines ([#139](https://github.com/imsid/mashpy/issues/139)) ([cc20540](https://github.com/imsid/mashpy/commit/cc2054029fbe109daaf97a850e1da3576f4439bd))
* **workflows:** remove WorkflowStrategy; every workflow is a step pipeline ([#145](https://github.com/imsid/mashpy/issues/145)) ([635a98c](https://github.com/imsid/mashpy/commit/635a98cc82dcb4ad4a78229a26ad96a9f4061fbe))


### Documentation

* **readme:** update readme with worfklows ([#147](https://github.com/imsid/mashpy/issues/147)) ([06a2652](https://github.com/imsid/mashpy/commit/06a2652c157c9224f2c4edc041d5a338fc0070fe))

## [0.16.1](https://github.com/imsid/mashpy/compare/mashpy-v0.16.0...mashpy-v0.16.1) (2026-07-06)


### Bug Fixes

* **storage:** recover from server-closed Postgres connections ([#134](https://github.com/imsid/mashpy/issues/134)) ([9863ce0](https://github.com/imsid/mashpy/commit/9863ce0be0509da3004b85623117875a02d45598))

## [0.16.0](https://github.com/imsid/mashpy/compare/mashpy-v0.15.0...mashpy-v0.16.0) (2026-07-05)


### Features

* **admin-ui:** cache breakdowns, participant/workflow log filters, workflow activity ([#129](https://github.com/imsid/mashpy/issues/129)) ([3a18d70](https://github.com/imsid/mashpy/commit/3a18d70e251bfaaf0801f1e77b935175c6eeaf3a))
* **admin-ui:** group sidebar nav into Deployment and Activity sections ([#126](https://github.com/imsid/mashpy/issues/126)) ([3760262](https://github.com/imsid/mashpy/commit/376026296391cca7d1564f522395fbd120de9edd))
* **evals:** synthetic evals — datasets, rubrics, experiments, scoring ([#124](https://github.com/imsid/mashpy/issues/124)) ([145b41f](https://github.com/imsid/mashpy/commit/145b41f9807777822efb4f2b50535f65b73e7452))
* **runtime:** attach masher workflows to built hosts when masher registers ([#128](https://github.com/imsid/mashpy/issues/128)) ([04a2671](https://github.com/imsid/mashpy/commit/04a267145e66397f49cfcdd35b950b9fb352f758))


### Documentation

* cover synthetic evals in the root README ([#131](https://github.com/imsid/mashpy/issues/131)) ([730af54](https://github.com/imsid/mashpy/commit/730af5479ce2738f84d31fb6de5482b6b0134b81))
* cover the evals subsystem in the module READMEs ([#132](https://github.com/imsid/mashpy/issues/132)) ([e6290b2](https://github.com/imsid/mashpy/commit/e6290b21187736e7f0e42d083890080a79aa1e14))
* position evals across the blog and publish the synthetic evals post ([#125](https://github.com/imsid/mashpy/issues/125)) ([fe282b9](https://github.com/imsid/mashpy/commit/fe282b998cfa49795ae66a4a691c1219068e41c1))
* **review:** add synthetic evals design doc ([#121](https://github.com/imsid/mashpy/issues/121)) ([42e096b](https://github.com/imsid/mashpy/commit/42e096bb303ac66374da61d27905e87c8671a64b))

## [0.15.0](https://github.com/imsid/mashpy/compare/mashpy-v0.14.1...mashpy-v0.15.0) (2026-07-01)


### Features

* **admin-ui:** add copy-to-clipboard to message content, raw events, and trace/session IDs ([#120](https://github.com/imsid/mashpy/issues/120)) ([95456ff](https://github.com/imsid/mashpy/commit/95456ff8d5ef4a41e6ed248ad58bcdd5858aec9e))


### Bug Fixes

* **admin-ui:** truncate overflowing tool names and clamp long descriptions in tool cards ([#118](https://github.com/imsid/mashpy/issues/118)) ([dbd0237](https://github.com/imsid/mashpy/commit/dbd023720289337e3e61ea1fa4ac194ee101d54f))
* **api:** replace bare connection with AsyncConnectionPool in PostgresAPIEventStore ([#116](https://github.com/imsid/mashpy/issues/116)) ([f9dc28f](https://github.com/imsid/mashpy/commit/f9dc28f8a5fc3d49dfbe8faa182e68ab81d3a927))
* **ci:** match mashpy-v* tag pattern in docker-pilot and release-pilot ([#109](https://github.com/imsid/mashpy/issues/109)) ([6a6a0d0](https://github.com/imsid/mashpy/commit/6a6a0d03fcf9892fe61c5e8034a9c6ff6deba811))
* **ci:** pass explicit tag_name to gh-release on workflow_dispatch ([#111](https://github.com/imsid/mashpy/issues/111)) ([7ecad1a](https://github.com/imsid/mashpy/commit/7ecad1aedb36608282f3965e00d93639ae2c1f26))


### Documentation

* **index:** add Pilot quickstart as zero-code try-it-now path ([#112](https://github.com/imsid/mashpy/issues/112)) ([4f7e821](https://github.com/imsid/mashpy/commit/4f7e8218527519f1d445d18421633b26e2fc4ef6))
* **index:** clarify Pilot as a multi-agent host runtime ([#113](https://github.com/imsid/mashpy/issues/113)) ([00c4288](https://github.com/imsid/mashpy/commit/00c4288586dc4504c4bab44dfb8531deee33679d))
* **index:** rename "Start here" to "Learn More" ([#114](https://github.com/imsid/mashpy/issues/114)) ([584da66](https://github.com/imsid/mashpy/commit/584da6698a3d19a4640afcda4a77db9c53980a81))

## [0.14.1](https://github.com/imsid/mashpy/compare/mashpy-v0.14.0...mashpy-v0.14.1) (2026-06-30)


### Bug Fixes

* **pilot:** mock AdminCopilotSpec.build_llm in integration tests ([#107](https://github.com/imsid/mashpy/issues/107)) ([cdc38a2](https://github.com/imsid/mashpy/commit/cdc38a2f7b4288591bb1c2e82220728c0c846e8e))

## [0.14.0](https://github.com/imsid/mashpy/compare/mashpy-v0.13.0...mashpy-v0.14.0) (2026-06-29)


### Features

* **pilot:** merge mash-pilot into mashpy as src/pilot ([#105](https://github.com/imsid/mashpy/issues/105)) ([c615c00](https://github.com/imsid/mashpy/commit/c615c0094c561d3809b3e4cf848caa8d099e4f1f))


### Documentation

* add Moma and Pilot case study posts ([#103](https://github.com/imsid/mashpy/issues/103)) ([fbcafb9](https://github.com/imsid/mashpy/commit/fbcafb97282bfdcb1b58ee55fa683be5f8d94944))
* add Moma case study post ([#101](https://github.com/imsid/mashpy/issues/101)) ([9ef5f72](https://github.com/imsid/mashpy/commit/9ef5f723ea494db5ffdbca925a69380d3d804aec))


### Refactors

* **pilot:** slim spec.py to catalog loop, restore admin+quiz, update docs ([#106](https://github.com/imsid/mashpy/issues/106)) ([36f4250](https://github.com/imsid/mashpy/commit/36f42503fd1c542599a2110beb61f7c552f54451))

## [0.13.0](https://github.com/imsid/mashpy/compare/mashpy-v0.12.0...mashpy-v0.13.0) (2026-06-26)


### Features

* **llm:** full reasoning model support for OpenAI provider ([#95](https://github.com/imsid/mashpy/issues/95)) ([377d089](https://github.com/imsid/mashpy/commit/377d0899505cab346ce602a46344372515093639))


### Bug Fixes

* **llm:** resolve pylint, ruff, and pyright errors in base and openai providers ([#98](https://github.com/imsid/mashpy/issues/98)) ([3f7703a](https://github.com/imsid/mashpy/commit/3f7703a363cedf0c9897c72306f254e94dea3298))


### Documentation

* add core concepts page to Start Here ([#99](https://github.com/imsid/mashpy/issues/99)) ([4e00f85](https://github.com/imsid/mashpy/commit/4e00f85198f5a95c0711f18c3b3004e2c6a5ac5b))
* **concepts:** convert concept labels to subheaders ([#100](https://github.com/imsid/mashpy/issues/100)) ([f71d1ee](https://github.com/imsid/mashpy/commit/f71d1ee4fee5d1de607ff442a3fa3d1b4c625eb8))

## [0.12.0](https://github.com/imsid/mashpy/compare/mashpy-v0.11.0...mashpy-v0.12.0) (2026-06-24)


### Features

* **cli:** unify assistant_blocks rendering across REPL and workflow paths ([#93](https://github.com/imsid/mashpy/issues/93)) ([8ebe3f1](https://github.com/imsid/mashpy/commit/8ebe3f16f0cf27efa85a065adc50e2b29138633e))


### Bug Fixes

* **runtime:** scope finalize_structured_output to the final assistant turn ([#90](https://github.com/imsid/mashpy/issues/90)) ([e177ff0](https://github.com/imsid/mashpy/commit/e177ff0a2bea49c2c4352daf1dd3bda53556f1a7))

## [0.11.0](https://github.com/imsid/mashpy/compare/mashpy-v0.10.1...mashpy-v0.11.0) (2026-06-24)


### Features

* **api:** expose assistant_blocks through the reasoning trace endpoint ([#87](https://github.com/imsid/mashpy/issues/87)) ([8318331](https://github.com/imsid/mashpy/commit/83183315c505a7953012bdd2716af52a6794b849))
* **cli:** render response from assistant_blocks rather than response_payload.text ([#84](https://github.com/imsid/mashpy/issues/84)) ([7146b63](https://github.com/imsid/mashpy/commit/7146b63140ec75ca8455c9aca61f397b6e2410e0))
* **runtime,cli:** first-class structured output for workflow tasks ([d9b550b](https://github.com/imsid/mashpy/commit/d9b550b8cbbb3215d5ee1c05ee739ee84a84f2d0))

## [0.10.1](https://github.com/imsid/mashpy/compare/mashpy-v0.10.0...mashpy-v0.10.1) (2026-06-24)


### Bug Fixes

* **gemini:** raise retryable error on empty completed interaction; add 500 to server_error patterns ([#80](https://github.com/imsid/mashpy/issues/80)) ([0a1cca0](https://github.com/imsid/mashpy/commit/0a1cca0e6dde1e1accccc10df45fa28ce87e7c1f))

## [0.10.0](https://github.com/imsid/mashpy/compare/mashpy-v0.9.1...mashpy-v0.10.0) (2026-06-23)


### Features

* **admin-ui:** add Tools and Skills tabs with cards and detail views ([#76](https://github.com/imsid/mashpy/issues/76)) ([326099d](https://github.com/imsid/mashpy/commit/326099d1c03aa9979b96ac54e54a085bd304c974))


### Documentation

* **admin-ui:** add README and AGENTS guide for the web-admin SPA ([#78](https://github.com/imsid/mashpy/issues/78)) ([ed4e8c8](https://github.com/imsid/mashpy/commit/ed4e8c857cbeb092b273f86ec45031906d8733a1))

## [0.9.1](https://github.com/imsid/mashpy/compare/mashpy-v0.9.0...mashpy-v0.9.1) (2026-06-23)


### Bug Fixes

* **gemini:** fall back to real Interaction when streaming produces no text for grounded responses ([#72](https://github.com/imsid/mashpy/issues/72)) ([c954629](https://github.com/imsid/mashpy/commit/c9546298b961eea8d5ee9557ff640763ce36f7a4))

## [0.9.0](https://github.com/imsid/mashpy/compare/mashpy-v0.8.0...mashpy-v0.9.0) (2026-06-23)


### Features

* **gemini:** add web_search flag to enable native google_search without MCP ([#65](https://github.com/imsid/mashpy/issues/65)) ([c3a0654](https://github.com/imsid/mashpy/commit/c3a06545c3738c7453ceb0cc0d6e65e413cf92fb))


### Bug Fixes

* **cli:** surface empty agent responses and MCP/tool errors in the REPL ([#70](https://github.com/imsid/mashpy/issues/70)) ([4daed1e](https://github.com/imsid/mashpy/commit/4daed1e704a02bd7cd313e920236d2df6afe0b49))
* **mcp:** _normalize_url no longer appends /mcp to paths starting with mcp ([#68](https://github.com/imsid/mashpy/issues/68)) ([3b8517e](https://github.com/imsid/mashpy/commit/3b8517e8a5ae3d78103097e7708ded79a3be28fc))

## [0.8.0](https://github.com/imsid/mashpy/compare/mashpy-v0.7.2...mashpy-v0.8.0) (2026-06-22)


### Features

* **gemini:** migrate GeminiProvider to the Interactions API ([#63](https://github.com/imsid/mashpy/issues/63)) ([4bf2512](https://github.com/imsid/mashpy/commit/4bf251224c85dd4ebfbb3782122db1c035817371))


### Documentation

* revise internals series posts and replace two-stores with persistence-store ([#60](https://github.com/imsid/mashpy/issues/60)) ([22fc70f](https://github.com/imsid/mashpy/commit/22fc70f9a1f7057a3dddf57edfdfb09d520f7a04))

## [0.7.2](https://github.com/imsid/mashpy/compare/mashpy-v0.7.1...mashpy-v0.7.2) (2026-06-22)


### Bug Fixes

* **mcp:** stop phantom session creation from MCP startup events ([#58](https://github.com/imsid/mashpy/issues/58)) ([1e42175](https://github.com/imsid/mashpy/commit/1e42175fc212549f1dc7227601b1abcd4dc19961))
* **telemetry:** eliminate token double-counting in session and trace aggregations ([#56](https://github.com/imsid/mashpy/issues/56)) ([5cdfe33](https://github.com/imsid/mashpy/commit/5cdfe33876fef4f0feaf6660414b598c1fd4d1d0))


### Documentation

* add /triage skill, NOTICE file, and dev flow note ([#59](https://github.com/imsid/mashpy/issues/59)) ([5a84c76](https://github.com/imsid/mashpy/commit/5a84c767165fcbc61eea0674148ad41808aa5c97))

## [0.7.1](https://github.com/imsid/mashpy/compare/mashpy-v0.7.0...mashpy-v0.7.1) (2026-06-21)


### Bug Fixes

* **packaging:** include SQL migration files in wheel ([fd75e51](https://github.com/imsid/mashpy/commit/fd75e51a90130a942240a0a504b186d2bcab3c7a))

## [0.7.0](https://github.com/imsid/mashpy/compare/mashpy-v0.6.12...mashpy-v0.7.0) (2026-06-21)


### Features

* **runtime:** expose cached token counts at trace and session level ([#48](https://github.com/imsid/mashpy/issues/48)) ([5108e71](https://github.com/imsid/mashpy/commit/5108e71c6ed64cb98c0b2119995ef1f677b929eb))


### Documentation

* add Code of Conduct and release process guide ([#44](https://github.com/imsid/mashpy/issues/44)) ([5c2057f](https://github.com/imsid/mashpy/commit/5c2057f017ce9c60cfccf3a0f59fde3674b6fa94))
* correct posts for the one-session model ([9e310e7](https://github.com/imsid/mashpy/commit/9e310e719a9d6bc948f87a81f4c1e7fd69c80ce6))
* correct posts for the one-session model ([e4a0010](https://github.com/imsid/mashpy/commit/e4a00108b8770979e4cfc140c80eb7a3046a78cb))
* fix prose and nav issues in index and product brief ([#49](https://github.com/imsid/mashpy/issues/49)) ([2d1e949](https://github.com/imsid/mashpy/commit/2d1e9494c62f324a2406966adc6e09838f432c8e))
* update blog posts from telemetry UI to the admin dashboard ([7054f8f](https://github.com/imsid/mashpy/commit/7054f8f258639f6c044a6abf3177df5e4dd43c37))


### Refactors

* **runtime:** split RuntimeStore and remove SQLite memory backend ([#52](https://github.com/imsid/mashpy/issues/52)) ([8bea95e](https://github.com/imsid/mashpy/commit/8bea95e0f7cbf859748c59c15ecb78f887678eb7))

## 0.6.12

Baseline release. Automated changelog entries begin with the next release;
earlier history lives in the git log and release tags.
