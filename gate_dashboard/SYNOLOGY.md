# Gate Trading Desk on a Synology DS923+

Install Gate as a single application on an 8 GB NAS. The `gate-desk` project contains the
dashboard, its historical data, strategy files and paper journals. It connects directly to
public market feeds. It needs no separate network server or change to your internet route.

**Choose how to open the dashboard in step 3.** Both browser options support full controls.
The NAS keeps running when you close the browser.

| Access                              | What to use             | What runs on the NAS                                  |
| ----------------------------------- | ----------------------- | ----------------------------------------------------- |
| Windows and Android away from home  | Option A, private HTTPS | Dashboard plus its own Tailscale and Caddy containers |
| Windows on the trusted home network | Option B, SSH tunnel    | Dashboard only                                        |
| Validate or stage without a browser | Base Compose file       | Dashboard only, with an internal listener             |

For remote controls on both devices, choose A. You can install it on a fresh NAS with a
changing public IP and no router access. You can also join an existing private Tailscale
network. Leave internet routing on each device unchanged.

## 1. Prepare DSM and Windows

1. On the home LAN, open DSM. Confirm the DSM version under **Control Panel → Info Center**.
   These steps assume DSM 7 with [Container Manager](https://www.synology.com/en-us/dsm/packages/ContainerManager)
   and Docker Compose v2. Install Container Manager in Package Center. The
   [DS923+](https://global.download.synology.com/download/Document/Hardware/DataSheet/DiskStation/23-year/DS923%2B/enu/Synology_DS923%2B_Data_Sheet_enu.pdf)
   uses a Linux amd64 image.
1. Check that DSM time synchronization works. Reserve **30 GiB free initially** for the
   transfer, extracted data, images and journals, plus separate backup space. Check the
   current archive size before copying. Use local NAS storage.
1. Create a non-administrator DSM user called `gatedesk`. Give it no management access.
   Create an administrator-only [shared folder](https://kb.synology.com/en-us/DSM/help/DSM/AdminCenter/file_share_create?version=7)
   called `gate-setup` on volume 1. Restrict SMB access and leave public sharing off. The command
   examples use `/volume1`. Adjust that prefix if your folders are on another volume.
1. In WSL, [build the local transfer package](#build-the-local-transfer-package).
   The last command opens the new folder in Windows Explorer.
1. Copy the **contents** of that folder to `\\NAS-LAN-IP\gate-setup` using Windows Explorer on
   the home network. Replace `NAS-LAN-IP` with the address shown in DSM. Confirm that
   `dashboard.tar.gz`, `market.tar`, `strategy.tar`, `desk.tar`, `SYNOLOGY.md` and
   `SHA256SUMS` are at the top level. Keep these local files private.
1. In **Control Panel → Terminal & SNMP**, temporarily enable SSH for setup. Restrict access
   to the trusted LAN using the DSM firewall, keeping the current DSM admin session open.
   Do not expose SSH, DSM, Docker, SMB or this service through the router. Follow
   [Synology's SSH sign-in steps](https://kb.synology.com/en-us/DSM/tutorial/How_to_login_to_DSM_with_root_permission_via_SSH_Telnet).
   In Windows PowerShell, substitute the actual administrator and NAS address. Verify the
   SSH host key before entering the password.

   ```powershell
   ssh adminname@NAS-LAN-IP
   ```

1. In the **NAS SSH terminal**, enter `sudo -i` and authenticate. Run NAS commands
   as administrator in this session. Stop on any error. Check the paths and verify
   the transfer before loading anything.

   ```bash
   cd /volume1/gate-setup
   docker compose version
   df -h /volume1
   id gatedesk
   sha256sum -c SHA256SUMS
   ```

   Every file must say `OK`. If `docker compose` is unavailable, update Container Manager
   and check its Compose version before continuing. Some installations use `docker-compose`
   for the v2 executable. If `docker-compose version` reports v2, substitute that spelling
   throughout, including in Task Scheduler. Keep the transfer folder admin-only.

## 2. Install and check the application

Use a fresh `/volume1/docker/gate-desk` directory. If you already have a deployment, see
the upgrade instructions below. Keep the project directory accessible only to administrators.
Check DSM's inherited folder permissions as well as the file modes.

```bash
set -eu
umask 077
cd /volume1/gate-setup
docker image load -i dashboard.tar.gz
mkdir /volume1/docker/gate-desk
cd /volume1/docker/gate-desk
chmod 700 .
tar -xf /volume1/gate-setup/desk.tar
chown -R root:root .
mkdir state strategy formations
tar -xf /volume1/gate-setup/market.tar
tar -xf /volume1/gate-setup/strategy.tar -C strategy
mkdir -p strategy/strategies/altcoins/artifacts/hourly_rl/shadow
chown -R "root:$(id -g gatedesk)" market strategy
chmod -R u=rwX,g=rX,o= market strategy
chown -R "$(id -u gatedesk):$(id -g gatedesk)" state formations
chmod 700 state formations
printf 'DESK_UID=%s\nDESK_GID=%s\n' "$(id -u gatedesk)" "$(id -g gatedesk)" > .env
chmod 600 .env
docker compose -p gate-desk config -q
docker compose -p gate-desk run --rm --no-deps dashboard --validate-strategies
```

Confirm validation passes for every listed package. The app can write only to the `state` and `formations`
data folders and temporary memory. The market archive and packaged strategy files are read-only. Keep Gate API
keys, testnet credentials, exchange account journals and the workstation's `gate_dashboard/.env`
off the NAS. The guarded paper strategy uses public data.
If validation fails, check the manifest in `strategy/strategies/dashboard.toml`, the
packaged model files and the service user's permissions.

Once the dashboard is running, you can [upload a trusted Python script](README.md#upload-a-strategy)
from **Strategies → Import strategy**. To upload, replace or delete a script, read the code
as the NAS administrator from `/volume1/docker/gate-desk/state/strategy-imports/upload.key`.
The dashboard saves uploads under `state/strategy-imports/` and revalidates enabled
scripts on restart. Only restore this directory from a trusted backup.

## 3. Choose how to open the application

Follow **one** option. Docker Compose [merges the override automatically](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/).
For staging alone, `docker compose -p gate-desk up -d` with no override starts only
the app. Check `docker compose -p gate-desk ps` for `healthy`. The listener is inside the
container. Stop staging with `docker compose -p gate-desk down` before adding browser access.

### Option A. Private HTTPS for Windows and Android

The app has its own private name, `gate-desk`, and requests access to TCP 443 only. It
publishes no port on the NAS. It uses [direct connections or encrypted relays](https://tailscale.com/kb/1257/connection-types)
and needs outbound connectivity to Tailscale. No router forwarding is needed.

1. Install the official [Windows](https://tailscale.com/kb/1022/install-windows) and
   [Android](https://tailscale.com/download/android) clients. Sign into the same private
   Tailscale network, called a tailnet, with your own account. Enable MFA at your sign-in
   provider. Enable [device approval](https://tailscale.com/kb/1099/device-approval)
   and approve your two devices. Keep the laptop and phone user-owned and untagged.
1. In the [admin console](https://login.tailscale.com/admin), open **DNS**. Enable MagicDNS
   and [HTTPS certificates](https://tailscale.com/kb/1153/enabling-https). Note the tailnet
   suffix, such as `example-name.ts.net`. The machine names appear in public certificate
   transparency logs. Use neutral names. Keep Funnel and device sharing disabled.
1. Under **Access controls**, replace `owner@example.com` below with the exact **login name**
   shown for your user, including its domain. For a new, dedicated tailnet the following is a
   complete example. If you already have a policy, add the new tag to `tagOwners`,
   append the new entry to `grants` and preserve all unrelated entries. Review any broad
   allow-all grants or ACLs. Permissions
   [combine across grants](https://tailscale.com/kb/1538/grants-syntax). Use the policy
   preview to confirm only your login has these permissions. Save the policy.

   ```json
   {
     "tagOwners": {
       "tag:gate-desk": [
         "owner@example.com"
       ]
     },
     "grants": [
       {
         "src": [
           "owner@example.com"
         ],
         "dst": [
           "tag:gate-desk"
         ],
         "ip": [
           "tcp:443"
         ]
       }
     ]
   }
   ```

1. Back in the NAS terminal, substitute your actual login and tailnet DNS suffix below.
   Use the exact lowercase hostname without scheme, port, wildcard or trailing dot.
   Create the private identity folder and enable only the HTTPS override.

   ```bash
   set -eu
   cd /volume1/docker/gate-desk
   test ! -e compose.override.yaml
   mkdir -p identity
   chmod 700 identity
   chown 10001:10001 Caddyfile
   chmod 600 Caddyfile
   printf '%s\n' 'OWNER_LOGIN=owner@example.com' 'DESK_HOST=gate-desk.example-name.ts.net' >> .env
   cp compose.remote.yaml compose.override.yaml
   docker compose -p gate-desk config -q
   ```

1. In `/volume1/docker/gate-desk` run the following. The first download requires access
   to Docker Hub. The local dashboard image is already loaded.

   ```bash
   docker compose -p gate-desk up -d
   docker compose -p gate-desk logs --tail=80 tailscale
   ```

1. Open the sign-in URL from the Tailscale log on your laptop. Keep it private. Sign in as
   the owner. In **Machines**, approve `gate-desk`, then select **… → Edit tags** and apply
   `tag:gate-desk`. If the login times out, restart only that Tailscale service and read its
   latest log. The [container settings](https://tailscale.com/docs/features/containers/docker/docker-params)
   persist its identity without a reusable login key.
1. Copy the actual fully qualified machine name from **Machines**. If it differs from `DESK_HOST`
   in `.env`, edit that one line, then run
   `docker compose -p gate-desk up -d --no-deps --force-recreate access`. Check status.

   ```bash
   docker compose -p gate-desk ps
   docker compose -p gate-desk exec -T tailscale tailscale --socket=/tmp/tailscaled.sock serve status
   ```

1. On the laptop with Tailscale connected, open `https://gate-desk.example-name.ts.net/#shadow`
   using the actual name. Bookmark this address on both devices. Keep the full name for TLS.
   Confirm live prices update, then turn off Wi-Fi on Android and repeat over cellular.
   Test that disconnecting Tailscale prevents a **new** page load.
1. Test a backtest from the laptop and a paper start and stop from the phone. If another
   tailnet account is available, verify it cannot open the dashboard. Avoid testing testnet
   order actions. No exchange credentials are provisioned.

[Tailscale Serve](https://tailscale.com/kb/1312/serve) terminates HTTPS and attaches the user's
identity. The [access filter](synology/desk/Caddyfile) accepts only the configured login, host
and HTTPS scheme. For POST requests it checks the exact browser origin before translating the
request to the dashboard's loopback address. Keep the filter and app in this private namespace.
Do not publish ports 8765 or 8787, add untrusted containers to the namespace, or disable
[the app's origin check](service.py).

### Option B. Local access from a Windows laptop

Choose this only on a trusted NAS where SSH local forwarding is permitted and port 8765
is free. [Host networking](https://docs.docker.com/engine/network/drivers/host/) lets the
app listen on the NAS's `127.0.0.1:8765`. **Other local users and services on the NAS can
access all controls.** Use A on a shared NAS. No Tailscale account is needed for B.

1. In the NAS terminal, enable the SSH option.

   ```bash
   set -eu
   cd /volume1/docker/gate-desk
   test ! -e compose.override.yaml
   cp compose.ssh.yaml compose.override.yaml
   docker compose -p gate-desk config -q
   docker compose -p gate-desk up -d
   docker compose -p gate-desk ps
   ```

1. On your laptop, open a separate PowerShell window. Use your DSM login and LAN address
   to create an [SSH local forward](https://man.openbsd.org/ssh.1). Keep this window open.

   ```powershell
   ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:127.0.0.1:8765 adminname@NAS-LAN-IP
   ```

1. Open `http://127.0.0.1:18765/#shadow` on the laptop. Verify the imported strategies and a backtest.
   Press **Ctrl+C** to close only the tunnel. Reopen it whenever you want to use the app.
   If DSM refuses forwarding, use A. Keep SSH restricted to the trusted LAN.

### Switching access later

Stop any paper run first. In `/volume1/docker/gate-desk` run `docker compose -p gate-desk down`
**with the current override still present**. Move `compose.override.yaml` aside. If returning to
A, reuse `identity` and edit the existing two settings in `.env` instead of appending duplicates.
Apply only the chosen option. Never combine host networking with the HTTPS containers.
Close the root shell with `exit` and close the SSH session after setup. Disable SSH in DSM
when you no longer need it.

## 4. Move the paper test to the NAS

1. Keep the workstation session active until the NAS passes the staging tests. Choose a
   variant with **Backtest** support. Use identical settings, scenarios and input data on
   both machines. Compare trade counts, net results, costs and drawdown.
1. Stop any disposable NAS run. When ready, stop the workstation shadow run from its Shadow tab
   and save its run ID. Keep the old journal separately. Do not copy an active SQLite file or
   point both machines at the same journal.
1. In the NAS dashboard, select **Shadow → Altcoin pairs · 5 min guarded → Focused → Start shadow**
   at least five minutes before the next UTC hour. The new paper book starts flat with 10,000
   simulated USDT by default. The strategy warms up three minutes before each hour, scans
   around ten seconds after it, and waits five minutes from the boundary for simulated fills.
1. Close the browser. Reopen it later on a connected device and select the same strategy. Verify that the
   run ID persists, the journal contains minute equity samples, and a `signal` event appears
   each hour. A scan can succeed with zero trades. A timeout shows `degraded` until a successful
   later scan. Check the public Gate and Binance feeds and DSM clock if it persists.
1. Monitor CPU, RAM and swap for 24 hours, including an hourly scan during a backtest. The app
   and all its workers share the 3 GiB limit. **Run all** starts strategies in parallel.
   Select a single strategy on the NAS if memory is tight. The longest guarded backtest used
   approximately 1.33 GiB of worker memory on the development machine. If scans slip, keep
   heavy replays on the workstation. Check that the NAS can reach the public feeds on
   `api.gateio.ws`, `fx-ws.gateio.ws`, `fapi.binance.com` and `fstream.binance.com`.

## 5. Keep the application running

- Enable **Control Panel → Hardware & Power → General → Power Recovery** where available.
  Remove conflicting scheduled shutdowns, check time synchronization and configure a supported
  UPS if available. Ensure the storage volumes are mounted after a reboot.
- Services [restart unless stopped](https://docs.docker.com/engine/containers/start-containers-automatically/)
  and rotate logs. A deliberately stopped project stays stopped. Protect `identity` like
  a password when using private HTTPS.
- **Active Shadow accounts with a checkpoint resume automatically.** Keep the same `state`
  mount, strategy files and feed settings. Verify the original run ID and a `resumed`
  journal entry after reboot. Check positions, funding and fresh marks. Missed signals
  may be skipped. **Stop shadow** ends a session permanently. For interrupted sessions,
  see [Resume a Shadow test](README.md#resume-a-shadow-test).
- Before the long run, reboot with a disposable paper session. Verify the app returns, the
  journal remains visible and the selected access method works. For A, check the same private
  name over mobile data. Start the intended session afterward.
- Back up `state`, `formations`, the versioned application and strategy files and
  protected settings to a separate encrypted location. Keep [SQLite WAL](https://www.sqlite.org/wal.html)
  on NAS-local storage. Use the [online backup API](https://www.sqlite.org/backup.html)
  for a running journal, or stop the dashboard before copying the entire state directory.
  Test a restore into a new directory.

### Get an alert if the guarded shadow stops

Configure DSM notifications and test delivery. After starting the intended session, open
[Task Scheduler](https://kb.synology.com/en-us/DSM/help/DSM/AdminCenter/system_taskscheduler?version=7)
and choose **Create → Scheduled Task → User-defined script**. Schedule every five minutes.
Use an administrator-controlled task running as root for Docker access, with **Send run details
only when the script terminates abnormally**. Paste the following with your volume path.
Keep the project directory administrator-only because the task trusts its Compose files.

```sh
set -eu
PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH
cd /volume1/docker/gate-desk
docker compose -p gate-desk exec -T dashboard python - <<'PY'
import json
import time
from urllib.request import urlopen

with urlopen("http://127.0.0.1:8765/api/snapshot", timeout=10) as response:
    status = json.load(response)
run = status["shadows"].get("altcoin_pairs_5m_guarded")
if not run:
    raise SystemExit("No guarded shadow run")
if run["state"] != "running":
    raise SystemExit(run.get("reason") or "Guarded shadow stopped")
if run["selection"]["profile"] != "focused":
    raise SystemExit("Unexpected shadow profile")
print("Shadow running", run["id"], int(time.time()))
PY
```

Run the task manually with the disposable session stopped to confirm an alert, then again
with the session running. Disable it during planned maintenance. This checks local process
availability and paper status. Check feed freshness in the selected strategy.
Test remote connectivity separately because a powered-off NAS
cannot send an alert about itself.

### Troubleshooting and rollback

- **App unavailable.** In `/volume1/docker/gate-desk`, run `docker compose -p gate-desk ps`
  and `docker compose -p gate-desk logs --tail=80 dashboard`. For B, check the tunnel and
  use the laptop's loopback URL. For A, check device approval, the `tag:gate-desk` tag,
  key expiry, MagicDNS, the machine name and both access containers.
- **HTTPS returns 403.** Check `OWNER_LOGIN`, `DESK_HOST` and the bookmark. After changing
  settings, recreate `access` as in step 3. Keep the client devices untagged and retain
  the identity and origin checks. Revoke a lost device promptly in Tailscale.
- **Maintenance.** Stop the paper run and close browser tabs. In `/volume1/docker/gate-desk`,
  run `docker compose -p gate-desk down`. This leaves the files in place. Make a consistent
  backup and preserve `.env`, the selected override, any `identity`, `formations` and `state`.
  Stage updates separately and validate the strategy and a backtest before using them.
  Restore the matching image, configuration, data and backup to roll back. Start with
  `docker compose -p gate-desk up -d`. Never run two copies against the same state.

## Build the local transfer package

Run from the repository root in WSL with Docker, `shared_data/market/` and the sibling
`../TestStrategy` checkout. These commands package the altcoin plugins. For frozen models
stored outside `strategies/altcoins/`, follow `../TestStrategy/strategies/README.md` to set
`TESTSTRATEGY_RUNTIME` before building. Check the inputs for private files. For a new release,
use a new image tag and update the Compose image reference to match.

```bash
set -euo pipefail
umask 077
runtime="${TESTSTRATEGY_RUNTIME:-$PWD/../TestStrategy/strategies/altcoins}"
test -d "$runtime/artifacts/hourly_rl"
test -d "$runtime/pairs"
mkdir -p .cache
out="$PWD/.cache/gate-synology-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -m 700 "$out"
docker build --platform linux/amd64 -f gate_dashboard/synology/Dockerfile -t gate-desk:local-1 .
docker image save gate-desk:local-1 | gzip -1 > "$out/dashboard.tar.gz"
tar -cf "$out/desk.tar" -C gate_dashboard/synology/desk \
    compose.yaml compose.remote.yaml compose.ssh.yaml Caddyfile serve/serve.json
tar --exclude='*.tmp' --exclude='*.part' -cf "$out/market.tar" -C shared_data market
tar --exclude='__pycache__' --exclude='*.env' --exclude='*.sqlite*' --exclude='*.key' \
  --exclude='*.pem' --exclude='*.log' --exclude='artifacts/hourly_rl/shadow' \
  --transform='s|^|strategies/altcoins/|' -cf "$out/strategy.tar" -C "$runtime" artifacts/hourly_rl pairs
(
  cd ../TestStrategy
  tar -rf "$out/strategy.tar" strategies/dashboard.toml strategies/altcoins.py \
    strategies/altcoins_one_pair.py strategies/altcoins/display.js research/__init__.py research/altcoins/*.py
)
cp gate_dashboard/SYNOLOGY.md "$out/"
cd "$out"
sha256sum dashboard.tar.gz market.tar strategy.tar desk.tar SYNOLOGY.md > SHA256SUMS
explorer.exe "$(wslpath -w "$out")"
```

The [Dockerfile](synology/Dockerfile) uses pinned [dashboard dependencies](dependencies.txt)
and an allowlist of source files. Test the NAS, device connections and power recovery
before relying on a long run.
