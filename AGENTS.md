# lightycon — repository delta

This repository is public from its first push. Keep code, documentation,
fixtures and history suitable for public distribution.

- Never add secrets, tokens, credential files, personal or household names,
  private topology, real device addresses or personal data. Do not copy resolved
  service environments. Use neutral language and generic device names.
- Examples and tests use loopback or documentation IPv4 ranges `192.0.2.0/24`,
  `198.51.100.0/24`, `203.0.113.0/24`; synthetic MACs start `02:00:00:`.
- Keep deployment-specific values configurable with loopback-only defaults.
  Real values and credentials belong to the owning deployment repository.
- Keep HTTP headers, JSON keys and MQTT topic structure compatible. Contract
  changes go through the agreed contract review process before implementation;
  preserve reader/fake rollout gates. `docs/contract-v2.md` is agreed v2;
  playback/settings v2 is implemented in this branch, with library work pending.
  The contract alone does not authorize further implementation or deployment.
- Bind work to one authorized tracker ticket and record worker attribution
  before material changes. A coordinator may record it for an offline worker.
  Never publish private tracker URLs, account details or internal discussions.
- Author changes only in this repository. Do not push, release, deploy, edit
  another repository or change historical release metadata without authorization.
- Never weaken assertions, environment guards, loopback isolation or request
  limits to make tests pass. The fake imports `service/farbspiel.py` and uses
  isolated state and in-memory devices; it must never reach real devices.

Run the complete local gate:

```sh
./scripts/test.sh
```

Individual suite commands, from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_farbspiel.py'
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_lights_fake.py'
```

Review changes for secrets and personal data before every commit. State actual
test results, including any skipped loopback checks. The coordinator manages the
public doctrine submodule at `doctrine/` and release/version migration gates.
