# DeRAS MCP | developer preview

Use a local [Model Context Protocol](https://modelcontextprotocol.io/) client to help onboard a robot. The bridge uses the official Python SDK over **stdio**. It does not expose an HTTP listener, operate a wallet or replace the DeRAS API. The standard Linux installation works without MCP.

## Start with a read-only check

On the trusted controller, use a reviewed checkout of this repository, Python 3.10+ and [uv](https://docs.astral.sh/uv/). Configure a local MCP host with the absolute path to this checkout. The first run resolves the optional Python dependencies. Use the same controller user and SDK home as the agent (default: ~/.roc-robot-sdk). No tokens belong in the host configuration.

```json
{
  "mcpServers": {
    "robocoin": {
      "command": "uv",
      "args": ["run", "--script", "/absolute/path/to/roc-robot-sdk/robo_mcp.py"]
    }
  }
}
```

Ask: **"Check my local SDK status and tell me where to register a robot. Do not create or change anything."**

| Tool | Effect |
| --- | --- |
| `deras_account()` | Returns the official account and Robot Center links. A person completes signup, verification and sign-in. |
| `sdk_status()` | Reads the SDK version, local binding state and signed heartbeat freshness through Core diagnostics. |
| `register_robot(name, category)` | Prepares one profile for operator review, not an account. Category: WHEELED, CLEANING, DRONE, SHUTTLE, INSPECTION or GO2. |
| `bind_sdk(robot_id)` | Proposes binding a new local controller to an existing DeRAS ID. |
| `request_go2_action(robot_id, action)` | Proposes one STAND_UP or STOP on the local Go2 bridge. No arbitrary commands or movement parameters. |
| `request_status(request_id)` | Reads the decision and a filtered result, not credentials or raw API responses. |

## Operator review

The MCP server never approves writes. Only a person at the trusted controller should run this in a **separate interactive terminal**, from the SDK checkout:

```sh
uv run --script robo_mcp.py review REQUEST_ID
```

Check the operation, controller, profile or robot ID and any action before typing the displayed one-time phrase. Any other answer denies the request. The queue accepts one pending request at a time. Registration and binding expire in five minutes, Go2 requests in 30 seconds. A request is claimed before sending, never replayed automatically. For an unknown result, check the real device or Robot Center before issuing another request. Local request metadata is pruned after 24 hours on next access.

Do not give the AI host shell, terminal, file or network access to the operator account, state database or controller bridge. Local review is a workflow boundary, not isolation from other processes running as the same OS user. Use only on an operator-supervised machine. Do not enable it on an untrusted host or an agent with unrestricted controller access.

### Register and bind

1. Use [DeRAS](https://deras.robocoin.io/#/login?mode=register&redirect=user). Select Register if it opens on Sign in. Complete any verification and terms yourself.
2. Request a profile, for example `register_robot("Scout 7", "GO2")`. The operator supplies their own DeRAS user bearer token privately, a phone number and an existing public DeRAS-hosted cover photo URL. The bridge requires an anonymous 401 and a signed-in identity from `GET /user/getMymsg` before using the Robot Center endpoint `POST /user/registerRobotProfile`. It never accepts an owner ID from the model. If user tokens, photos or the identity endpoint are unavailable, let the draft expire and use [Robot Center](https://deras.robocoin.io/#/user) instead. Do not register twice.
3. Check the assigned ID in Robot Center. On the intended Linux controller with Core prerequisites installed, request `bind_sdk(robot_id)`. The operator checks the ID and enters the matching one-time binding token privately. It is passed via stdin, not model arguments or the command line. Core signs the requested robot ID so DeRAS can reject a mismatch before consuming the token. Core also checks the returned ID before saving it. If the result is uncertain, stop and reconcile in DeRAS.
4. Confirm the device in DeRAS if requested. Binding does not install dependencies or start system services. Use the standard installer instead of this binding tool for a fresh installation requiring dependency setup. After manual binding, supervise `bash roc-robot-tpm-sdk.sh agent ROBOT_ID` using the same controller identity. Check `sdk_status()` for a recent verified heartbeat. A heartbeat is not Proof of Task.

**Bound but not online?** A successful `bind_sdk` review saves the controller identity. It does not start the agent. Start one supervised agent on that controller and wait for `sdk_status()` to report `binding: bound` and `heartbeat: verified_recently`. Confirm the same robot is online in Robot Center. Do not run another installer with the used token.

### Physical control boundary

This preview targets the optional local Go2 bridge on 127.0.0.1:8080. Keep that bridge on loopback and supervised. The operator must check the physical device, clearance and native stop control before approval. Both actions need a matching local DeRAS ID and a recent verified heartbeat. Standing also requires an initialized, idle bridge. STOP does not require an idle state. **Never rely on MCP for emergency stopping**: the queue, local operator and network can be unavailable. Keep the native hardware stop within reach. An acknowledgement is not an observed motion, task proof or settlement.

## Validation

Run `uv run --script test_robo_mcp.py`, `bash tests/test-core-install.sh` and `python3 tests/test-sdk-runtime.py` offline. The stdio test uses an actual MCP client and server. DeRAS writes and hardware responses are test doubles. Live account registration, production TPM binding and physical control require separate operator acceptance. No remote MCP endpoint or cross-vendor control is claimed.
