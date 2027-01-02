# amw-demo

Agent Middleware (AMW) is a hosted gateway that sits between AI agents and the tools they call. An agent gets a signed permit that scopes what it may do, calls the tool through the gateway, and gets back a signed receipt that can be checked offline against the published public key. This repo shows that loop in a few minutes using only the public API.

## Quickstart (under 5 minutes)

Needs Python 3.10 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install amw-demo-echo
amw-demo-echo --version
```

From a clone of this repository:

```bash
git clone https://github.com/agentmiddleware/amw-demo.git
cd amw-demo
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
amw-demo-echo --version
```

Check that the command reports 0.2.1 or newer before setting credentials.
If the command is missing, stop and check your environment. Older copies
of `examples/permit_echo_retry.py` can start a new call even when passed
`--help` or `--resume`. Never use an old script to check the version.

If this environment already has the previous distribution installed,
remove it before installing `amw-demo-echo`. Installing the new name
does not replace `amw-demo`. Uninstalling `amw-demo` afterward can
remove the shared `amw_demo` files and console scripts.

```bash
python -m pip uninstall amw-demo
python -m pip install amw-demo-echo
```

No key needed, verify the published receipt. The example scripts and
offline fixtures ship in a clone of this repository. They are not
included in the installed `amw-demo-echo` wheel.

```bash
python examples/verify_published_receipt.py
```

That downloads a real portable receipt and key snapshot published at
https://www.agentmiddleware.dev/proof/ and checks the signature offline.
Fully offline alternative:

```bash
python examples/verify_published_receipt.py --offline
```

A package-only install can still verify a receipt you already have:

```bash
python -m amw_demo verify receipt.json --keys trust-keys.json
```

Get a free demo key (no account needed) at
https://www.agentmiddleware.dev/demo-key/ or from a terminal:

```bash
curl -fsS -X POST https://api.agentmiddleware.dev/v1/demo/keys
```

The response includes `api_key` and `wallet_id`.

Have a key? In a private directory, start a [saved operation](#recover-an-interrupted-run)
with a new file. If interrupted, keep the file and follow the recovery steps below.

```bash
export AMW_API_KEY='<your key>'
export AMW_WALLET_ID='<your wallet id>'
amw-demo-echo --new echo.amw.db
```

To verify a receipt with a plain Ed25519 signature, run the following command.
For a tagged `Ed25519-sha256-envelope` signature, use the
[standalone verifier](https://www.agentmiddleware.dev/proof/).

```bash
python -m amw_demo verify receipt.json --keys trust-keys.json
```

The installation also provides the `amw-demo` console script, so
`amw-demo verify receipt.json --keys trust-keys.json` works the same way.

Add `--issuer URL` to check the receipt and key document against the issuer
you expect. The command returns one of three exit codes.

| Exit code | Meaning |
| --- | --- |
| 0 | The signature and requested checks passed. |
| 1 | The signature is invalid or the receipt does not match the expected data. |
| 2 | Verification was inconclusive. Check for an unknown or disabled key, unsupported format, or malformed or unreadable input. |

## Recover an interrupted run

Use a private directory on a local filesystem. On Windows the demo uses
a write through move. On POSIX it requires hard links and directory sync.
Recovery depends on the filesystem honoring those operations. A lost or
damaged drive still requires reconciliation with the provider.
The demo publishes the file only after it has saved both keys. If setup
stops before the file appears, no request has been made by that setup.
Keep any existing file and use it for recovery.

If you ran the quickstart, return to the directory holding the original
`echo.amw.db`. Use the same gateway, issuer, wallets, API key and transport.

```bash
amw-demo-echo --resume echo.amw.db
```

The command and recovery code ship together starting in 0.2.0. You can
also use `python -I -m amw_demo.echo --resume echo.amw.db` with the same
virtual environment. The isolated interpreter ignores a stale checkout
in your working directory. Both commands understand saved files from
the previous journaled example. Older packages lack these commands.

**Upgrading from 0.1.0**. Two different revisions used this version.
Keep the original database in place. Install the current checkout in
a fresh virtual environment, check the installed command as above and
pass the original file to `--resume`. If you have no operation file and
a call may have gone out, stop and reconcile with the operator. A stale
script paired with a stale package can still send a new call. Upgrading
one environment cannot change scripts run in another.

The SQLite file records both idempotency keys and the original permit
expiry before contacting AMW. It stores a fingerprint of the request
settings, the returned permit ID, whether a call might have been sent and
the receipt ID when known. It stores no API key. Keep this file private
and out of source control. Copying an old snapshot, editing or losing it
can defeat recovery. The installed command requires an explicit mode.
`--new FILE` starts a different operation and can incur another charge.
`--once` starts a fresh operation without a recovery file. Running the
current example launcher without arguments retains this one-off behavior.

* Before any possible tool call, recovery can repeat an interrupted
  permit request with the same key, exact expiry and original settings.
  An expired or over-cap plan mints a fresh permit within the hosted
  demo TTL cap for the same operation and keeps the tool request key.
  After minting, the demo stores the expiry and scopes the server returns.
* Immediately before calling the tool, the demo records that the request
  may have been sent. From then on, resuming only reads receipts for that
  permit. It requires a single matching success and verifies the signed
  wallet, tool, permit, request hash and receipt ID offline. A completed
  run can also be checked this way.
* If there is no receipt, more than one receipt, a mismatch, or an
  uncertain outcome, stop and reconcile with the operator and upstream
  tool. Even a crash between recording the send and actually making the
  call takes this conservative path. Missing evidence cannot establish
  that the action never happened.

This protects one demo run on one machine. For a real workflow, associate
the saved operation with your durable business ID and make the downstream
tool deduplicate by that ID too.

## What the full loop example proves, and what it does not

The example creates a temporary permit scoped to `partner.echo`, calls
the tool, retries with the same idempotency key and arguments, then
verifies the receipt offline. It proves three things:

1. A scoped permit authorizes one governed call within a small budget.
2. A retry with the same key returns the original receipt instead of dispatching again. A new key is a new request.
3. The receipt signature checks out offline against the published keys.

It does not prove the tool output was correct. Receipts sign hashes of the
request and response, not the content itself. It also says nothing about
calls that have no receipt: a missing receipt proves nothing. `partner.echo`
is a reference tool that only echoes its input back, so there is no real
side effect here.

## Getting a key

The demo key page https://www.agentmiddleware.dev/demo-key/ issues demo keys
through `POST /v1/demo/keys` (demo tenant, synthetic credits,
no account needed). Export the key as
`AMW_API_KEY` to run the full loop. If `AMW_API_KEY` is missing,
the example prints these instructions and exits without making any
authenticated calls. The published receipt check above works today with no key.

## Python client migration

Since 0.2.0, `create_permit` requires explicit credentials. This stops
old examples that read environment credentials automatically and ignore
recovery flags from obtaining a fresh permit with the updated package.
In your own code, check that the user intends to issue a permit before
constructing `AmwClient(api_key=os.environ["AMW_API_KEY"])`. The installed
command does this for you. Existing read methods still accept environment
credentials.

Always supply `idempotency_key` to `create_permit`. Use 1 to 128 printable
ASCII characters with no leading or trailing whitespace. Save the key
before the first request. Retry the same permit request with the same key,
even after a timeout. Generate a separate key for the tool call. The
installed demo command records both keys for you.

## Gateway and receipt settings

The demo sends requests to `https://api.agentmiddleware.dev`. Its default
transport uses the gateway's stateless `POST /mcp` endpoint. Both
`tools/call` requests send the same `Idempotency-Key` header, arguments and
explicit permit ID in `params._meta["io.agentmiddleware/permit_id"]`.
The wallet comes from the API key. Before retrying, the example checks
that the first receipt reports success for the expected wallet, permit,
tool and request hash. It checks the same fields and the receipt ID in the
signed portable receipt. The client uses a 60 second socket timeout.
An interrupted connection may leave the outcome unknown. Resume a saved
operation or reconcile the call before starting another run. The example
never switches transports or resends a failed tool call.

The hosted gateway currently labels receipts and key documents with
`https://api.thisisatest.tech`. The demo checks both labels against that
expected value independently of the HTTP address. For another gateway,
`AMW_BASE_URL` selects the HTTP address and supplies the default issuer label.
Use `AMW_EXPECTED_ISSUER` when the operator confirms a different label.
These labels are unsigned. Trust in the signing key still depends on a
trusted distribution channel. The historical sample always uses the
issuer label and key snapshot published with it.

If the CLI prints `AMW demo tool_not_found (MCP -32001)`, the gateway
could not find `partner.echo` for this call. A permit can be issued even
when that tool is missing. Ask the operator to confirm registration on
the serving gateway. Keep the operation file and follow the recovery
steps above. For support, share only that fixed error line. The rest of
the output can contain request keys and transaction details.

If `POST /mcp` returns HTTP 404 or the gateway rejects the host with HTTP
421, ask the operator to confirm the endpoint. A new run uses a new key.
If an earlier call has an uncertain outcome, reconcile it before starting
another run.

Only use compatibility mode when the gateway requires the deprecated REST
invoke endpoint. In Python, passing an explicit `service_id` to
`AmwClient.invoke` selects that endpoint. For the demo, select it before
starting a new run.

```bash
AMW_TRANSPORT=legacy-rest amw-demo-echo --new legacy.amw.db
```

## Running against a local gateway

`amw-demo-echo` honors `AMW_BASE_URL`, but it always calls
`partner.echo`, so it needs a gateway where that tool is registered.
A gateway started locally with `make quickstart` from
[agent-middleware](https://github.com/agentmiddleware/agent-middleware)
exposes a different tool, so the example stops at the tool call with an error
and a message that points here. To run the same loop on your own machine
(governed call, same key retry, offline receipt check) with no hosted key,
follow the local walkthrough that matches that gateway:
https://github.com/agentmiddleware/agent-middleware/blob/main/QUICKSTART.md

## Limits

These apply to AMW itself, not just this demo:

- The retry behavior above holds per idempotency key at the gateway. It does not make a remote side effect happen only once on its own: that also depends on the tool honoring the forwarded key (sent in the MCP call metadata), and a retry under a new key is always a new call. Permit call limits are optional and off by default.
- A call can end in a `delivery_uncertain` state: charged, outcome unknown, and never sent again automatically. Someone has to reconcile it against the upstream tool.
- Receipts sign hashes, not content, and do not prove the tool was right. Signing uses a single key held by the operator, offline verification trusts the issuing origin for key distribution, and there is no external transparency log.
- The wallet audit chain provides evidence of tampering, but does not prevent it. The ledger itself is not linked by hashes. Database administrators could still rewrite rows.
- Pilot scope: governed MCP calls only, through one configured upstream tool. There is no claim of isolation between tenants.

## Links

- Interactive docs: https://api.agentmiddleware.dev/docs
- OpenAPI spec: https://api.agentmiddleware.dev/openapi.json
- Agent docs: https://api.agentmiddleware.dev/llms.txt
- Security limitations: https://api.agentmiddleware.dev/SECURITY_LIMITATIONS.md

This repo speaks only to the public API above. It bundles no private code
and needs no private access except a demo key from the demo key page for
the full loop.

## License

Apache 2.0 (gateway is Fair Source, FSL-1.1)

See [LICENSE](LICENSE) and [NOTICE](NOTICE). The gateway source is at
https://github.com/agentmiddleware/agent-middleware.
