-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Provider

/-!
# Backup calls: a Hetzner Storage Box, DigitalOcean Spaces keys

Where a cloud install's backups go, made by the page with the cloud token, so that nobody has to
click through a console:

* **Hetzner**: a Storage Box, through Hetzner's second API (`api.hetzner.com`, `Dest.hetznerApi`),
  which takes the same token as the Cloud API. The box is made with a password the page makes up
  (`SecretKind.boxPassword`, needed by the API and never used again) and the new server's own ssh
  public key (`sshKeyOk`), which is how the server reaches the box. The page then reads the box
  (`getBox`) until it is active and has a user and host, and gives those to the server as feature
  keys.
* **DigitalOcean**: a Spaces access key with full access (`POST /v2/spaces/keys`); its response,
  which holds the access and secret key, goes back to the page, which gives them to the server as
  the bucket's feature keys.

A call's arguments land in its path or body only after `BackupCall.ok` has checked them, so every
path is a `PathOk` one and every body is JSON whatever the page sends. The ids in a read or delete
are the ones the gate itself read from the provider's answer to its own create (`parseBoxId`,
`findBoxId`, `parseSpacesKey`): the state machine sends no other.
-/

/-! ## Argument checks -/

/-- The name of a box or Spaces key the page makes: `suslik-` then 1–23 `[a-z0-9-]` (the
server's name and `-backups`, `suslik-k7m2-backups`). -/
def backupNameOk (n : Bytes) : Bool :=
  match Bytes.stripPrefix b!"suslik-" n with
  | some rest =>
    !(Bytes.beq rest []) && lenLe 23 rest && allBytes (fun c => isLower c || isDigit c || c = 45) rest
  | none => false

/-- A Storage Box location the page offers: `fsn1` or `hel1`. -/
def boxLocationOk (l : Bytes) : Bool := Bytes.beq l b!"fsn1" || Bytes.beq l b!"hel1"

def isB64Byte (c : UInt8) : Bool := isUpper c || isLower c || isDigit c || c = 43 || c = 47

def isKeyCommentByte (c : UInt8) : Bool :=
  isUpper c || isLower c || isDigit c || c = 64 || c = 46 || c = 95 || c = 45

/-- `n` base64 bytes, then nothing, or a space and a comment of 0–64 `[A-Za-z0-9@._-]`. -/
def keyTail : Nat → Bytes → Bool
  | 0, [] => true
  | 0, c :: rest => c = 32 && lenLe 64 rest && allBytes isKeyCommentByte rest
  | _ + 1, [] => false
  | n + 1, c :: rest => isB64Byte c && keyTail n rest

/-- What every OpenSSH ed25519 public key starts with: the type, then the base64 of the blob's
fixed head (the type's length and name, the key's length). -/
def ed25519Head : Bytes := b!"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI"

/-- An OpenSSH ed25519 public key line, as `ssh-keygen -t ed25519` writes it: `ssh-ed25519 `,
the 68 base64 bytes of the 51-byte blob, then optionally a space and a comment
`[A-Za-z0-9@._-]{0,64}`. No newline, no quote, no backslash: it goes into a JSON body as is. -/
def sshKeyOk (v : Bytes) : Bool :=
  match Bytes.stripPrefix ed25519Head v with
  | some rest => keyTail 43 rest
  | none => false

/-- A Spaces access key id: 1–64 `[A-Za-z0-9]`. -/
def accessKeyOk (k : Bytes) : Bool :=
  match k with
  | [] => false
  | _ :: _ => lenLe 64 k && allBytes (fun c => isUpper c || isLower c || isDigit c) k

/-! ## Calls -/

structure BoxArgs where
  name : Bytes
  location : Bytes
  sshKey : Bytes

inductive BackupCall
  | createBox (a : BoxArgs)
  | getBox (id : Bytes)
  | findBox (name : Bytes)
  | deleteBox (id : Bytes)
  | createSpacesKey (name : Bytes)
  | deleteSpacesKey (accessKey : Bytes)

def BackupCall.op : BackupCall → Op
  | .createBox _ => .createBox
  | .getBox _ => .getBox
  | .findBox _ => .findBox
  | .deleteBox _ => .deleteBox
  | .createSpacesKey _ => .createSpacesKey
  | .deleteSpacesKey _ => .deleteSpacesKey

/-- The provider whose cloud token the call uses, and whose mode it needs. -/
def BackupCall.provider : BackupCall → Provider
  | .createSpacesKey _ | .deleteSpacesKey _ => .digitalocean
  | _ => .hetzner

def BackupCall.dest : BackupCall → Dest
  | .createSpacesKey _ | .deleteSpacesKey _ => .provider .digitalocean
  | _ => .hetznerApi

/-- Whether the call's arguments may be used. -/
def BackupCall.ok : BackupCall → Bool
  | .createBox a => backupNameOk a.name && boxLocationOk a.location && sshKeyOk a.sshKey
  | .getBox id => serverIdOk id
  | .findBox n => backupNameOk n
  | .deleteBox id => serverIdOk id
  | .createSpacesKey n => backupNameOk n
  | .deleteSpacesKey k => accessKeyOk k

def BackupCall.method : BackupCall → Method
  | .createBox _ | .createSpacesKey _ => .post
  | .deleteBox _ | .deleteSpacesKey _ => .delete
  | _ => .get

def BackupCall.path : BackupCall → Bytes
  | .createBox _ => b!"/v1/storage_boxes"
  | .getBox id => Lst.append b!"/v1/storage_boxes/" id
  | .findBox n => Lst.append b!"/v1/storage_boxes?name=" n
  | .deleteBox id => Lst.append b!"/v1/storage_boxes/" id
  | .createSpacesKey _ => b!"/v2/spaces/keys"
  | .deleteSpacesKey k => Lst.append b!"/v2/spaces/keys/" k

/-- The JSON body of a Storage Box create: the smallest box, ssh only (no Samba, WebDAV or ZFS
folder), reachable from the server, with the server's key. The name, location and key have passed
`BackupCall.ok`, so they need no escaping; the password is a JSON string. -/
def boxBody (a : BoxArgs) : List Part :=
  [ .lit (cat [ b!"{\"name\":\"", a.name, b!"\",\"location\":\"", a.location
              , b!"\",\"storage_box_type\":\"bx11\",\"password\":\"" ])
  , .jsonStr [.secret .boxPassword]
  , .lit (cat [ b!"\",\"ssh_keys\":[\"", a.sshKey
              , b!"\"],\"access_settings\":{\"ssh_enabled\":true,\"reachable_externally\":true,"
              , b!"\"samba_enabled\":false,\"webdav_enabled\":false,\"zfs_enabled\":false},"
              , b!"\"labels\":{\"suslik\":\"backup\"}}" ]) ]

/-- The JSON body of a Spaces key create: full access to every bucket (DigitalOcean's
`fullaccess` grant takes an empty bucket name). The name has passed `BackupCall.ok`. -/
def spacesKeyBody (name : Bytes) : List Part :=
  [ .lit (cat [ b!"{\"name\":\"", name
              , b!"\",\"grants\":[{\"bucket\":\"\",\"permission\":\"fullaccess\"}]}" ]) ]

def jsonHeader : Bytes × List Part := (b!"Content-Type", [.lit b!"application/json"])

/-- The request for a backup call. -/
def BackupCall.request (id : UInt32) (c : BackupCall) : Request :=
  match c with
  | .createBox a => ⟨id, .post, c.dest, c.path, [authHeader, jsonHeader], boxBody a⟩
  | .createSpacesKey n => ⟨id, .post, c.dest, c.path, [authHeader, jsonHeader], spacesKeyBody n⟩
  | _ => ⟨id, c.method, c.dest, c.path, [authHeader], []⟩

/-! ## Reading ids from responses -/

/-- A box object's id: decimal digits (`serverIdOk`). -/
def boxIdOf (v : JValue) : Option Bytes :=
  match v.field b!"id" with
  | some (.num raw) => if serverIdOk raw then some raw else none
  | _ => none

/-- The id of the box a create (or get) response describes: `storage_box.id`. -/
def parseBoxId (body : Bytes) : Option Bytes :=
  match Json.parse body with
  | some j =>
    match j.field b!"storage_box" with
    | some v => boxIdOf v
    | none => none
  | none => none

def findNamedBox (name : Bytes) : List JValue → Option Bytes
  | [] => none
  | v :: rest =>
    match v.field b!"name" with
    | some (.str n) => if Bytes.beq n name then boxIdOf v else findNamedBox name rest
    | _ => findNamedBox name rest

/-- The id of the box named `name` in a list response (`storage_boxes`). -/
def findBoxId (name : Bytes) (body : Bytes) : Option Bytes :=
  match Json.parse body with
  | some j =>
    match j.field b!"storage_boxes" with
    | some (.arr xs) => findNamedBox name xs
    | _ => none
  | none => none

/-- The access key id a Spaces key create describes: `key.access_key`. -/
def parseSpacesKey (body : Bytes) : Option Bytes :=
  match Json.parse body with
  | some j =>
    match j.path [b!"key", b!"access_key"] with
    | some (.str k) => if accessKeyOk k then some k else none
    | _ => none
  | none => none
