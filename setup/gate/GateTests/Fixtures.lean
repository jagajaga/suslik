-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Encode

/-!
# Synthetic fixtures for the state machine's tests

Provider responses shaped like Hetzner's and DigitalOcean's, with made-up ids and names and
RFC 5737 addresses only. Nothing here comes from a real install.
-/

namespace Fixtures

/-- Secret values for rendering requests in tests. -/
def secrets : Secrets := ⟨fun
  | .cloudToken => some b!"tok"
  | .anthropicKey => some b!"sk-ant"
  | .openaiKey => some b!"sk-oa"
  | .setupCode => some b!"CODE"
  | .fetchToken => some b!"ghp"
  | .signinCode => some b!"pasted#code"
  | .feature f => some (Lst.append b!"key-" f.envName)
  | .boxPassword => some b!"Box-pw.1234567"⟩

def zoe : Bytes := "Zoë O'Neil".toUTF8.toList

def sha : Bytes := b!"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

def release : Release :=
  ⟨b!"1.2.0", sha, b!"https://github.com/jagajaga/suslik/releases/download/v1.2.0/setup.sh"⟩

/-- `POST /v1/servers` → 201. -/
def hetznerCreated : Bytes :=
  b!"{\"server\": {\"id\": 4711, \"name\": \"suslik-ab12\", \"status\": \"initializing\",
      \"public_net\": {\"ipv4\": {\"id\": 9, \"ip\": \"203.0.113.7\", \"blocked\": false},
                     \"ipv6\": null}, \"labels\": {\"suslik\": \"setup\"}},
    \"action\": {\"id\": 1, \"command\": \"create_server\"}, \"root_password\": null}"

/-- `GET /v1/servers?name=suslik-ab12` → 200, with another server listed first. -/
def hetznerFound : Bytes :=
  b!"{\"servers\": [
      {\"id\": 1000, \"name\": \"suslik-zz99\", \"public_net\": {\"ipv4\": {\"ip\": \"203.0.113.50\"}}},
      {\"id\": 4711, \"name\": \"suslik-ab12\", \"public_net\": {\"ipv4\": {\"ip\": \"203.0.113.7\"}}}],
    \"meta\": {\"pagination\": {\"page\": 1}}}"

/-- `POST /v2/droplets` → 202: no address yet. -/
def doCreated : Bytes :=
  b!"{\"droplet\": {\"id\": 3164494, \"name\": \"suslik-ab12\", \"status\": \"new\",
      \"networks\": {\"v4\": [], \"v6\": []}, \"tags\": [\"suslik\"]},
    \"links\": {\"actions\": []}}"

/-- `GET /v2/droplets/3164494` → 200: a private address listed before the public one. -/
def doActive : Bytes :=
  b!"{\"droplet\": {\"id\": 3164494, \"name\": \"suslik-ab12\", \"status\": \"active\",
      \"networks\": {\"v4\": [
        {\"ip_address\": \"10.110.0.2\", \"netmask\": \"255.255.240.0\", \"type\": \"private\"},
        {\"ip_address\": \"198.51.100.9\", \"netmask\": \"255.255.255.0\", \"type\": \"public\"}],
      \"v6\": []}}}"

/-- `GET /v1/servers/4711` → 200: switched off (its cloud-init does that when setup stops). -/
def hetznerOff : Bytes :=
  b!"{\"server\": {\"id\": 4711, \"name\": \"suslik-ab12\", \"status\": \"off\",
      \"public_net\": {\"ipv4\": {\"id\": 9, \"ip\": \"203.0.113.7\", \"blocked\": false},
                     \"ipv6\": null}, \"labels\": {\"suslik\": \"setup\"}}}"

/-- `GET /v1/servers/4711` → 200: running. -/
def hetznerRunning : Bytes :=
  b!"{\"server\": {\"id\": 4711, \"name\": \"suslik-ab12\", \"status\": \"running\",
      \"public_net\": {\"ipv4\": {\"id\": 9, \"ip\": \"203.0.113.7\", \"blocked\": false},
                     \"ipv6\": null}, \"labels\": {\"suslik\": \"setup\"}}}"

/-- `GET /v2/droplets/3164494` → 200: switched off. -/
def doOff : Bytes :=
  b!"{\"droplet\": {\"id\": 3164494, \"name\": \"suslik-ab12\", \"status\": \"off\",
      \"networks\": {\"v4\": [
        {\"ip_address\": \"198.51.100.9\", \"netmask\": \"255.255.255.0\", \"type\": \"public\"}],
      \"v6\": []}}}"

/-- `GET /setup/status` → 200, early in the run. -/
def statusRunning : Bytes :=
  b!"{\"steps\": [{\"id\": \"boot\", \"state\": \"done\"}, {\"id\": \"docker\", \"state\": \"running\"}],
    \"failed\": null, \"action\": null, \"done\": false, \"result\": null}"

/-- The new server's ssh public key, as its status gives it (synthetic: not a real key). -/
def sshKey : Bytes :=
  b!"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISyntheticKeyForTestsOnly0123456789abcdefgh0 root@suslik-ab12"

/-- `POST /v1/storage_boxes` → 201. -/
def boxCreated : Bytes :=
  b!"{\"storage_box\": {\"id\": 4242, \"name\": \"suslik-ab12-backups\", \"status\": \"initializing\",
      \"username\": null, \"server\": null}, \"action\": {\"id\": 7, \"command\": \"create_storage_box\"}}"

/-- `GET /v1/storage_boxes/4242` → 200, ready. -/
def boxActive : Bytes :=
  b!"{\"storage_box\": {\"id\": 4242, \"name\": \"suslik-ab12-backups\", \"status\": \"active\",
      \"username\": \"u123456\", \"server\": \"u123456.your-storagebox.de\"}}"

/-- `GET /v1/storage_boxes?name=suslik-ab12-backups` → 200, another box listed first. -/
def boxFound : Bytes :=
  b!"{\"storage_boxes\": [{\"id\": 1000, \"name\": \"other\"},
      {\"id\": 4242, \"name\": \"suslik-ab12-backups\"}], \"meta\": {}}"

/-- `POST /v2/spaces/keys` → 201. -/
def spacesCreated : Bytes :=
  b!"{\"key\": {\"name\": \"suslik-ab12-backups\", \"access_key\": \"DO00SYNTHETICKEY01\",
      \"secret_key\": \"synthetic/secret+key=0123456789\", \"grants\": [{\"bucket\": \"\",
      \"permission\": \"fullaccess\"}], \"created_at\": \"2026-12-07T09:00:00Z\"}}"

end Fixtures
