-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Wire
import GateTests.Fixtures

open Fixtures

/-! # The wire format and `stepBytes` -/

/-- Decoding the encoding gives back an input with the same encoding (`encodeInput` is
injective by construction: a tag, then fixed or length-prefixed fields). -/
def roundtrips (i : Input) : Bool :=
  match decodeInput (encodeInput i) with
  | some j => encodeInput j == encodeInput i
  | none => false

def ip : IPv4 := ⟨203, 0, 113, 7⟩

/-- One input per event tag, plus each code of the coded fields. -/
def everyInput : List Input :=
  [ .event (.chooseCloud .hetzner), .event (.chooseCloud .digitalocean), .event .chooseLinux
  , .setSecret .cloudToken b!"tok", .setSecret .anthropicKey b!"sk-ant", .setSecret .openaiKey b!"sk"
  , .setSecret .setupCode b!"CODE", .setSecret .fetchToken b!"ghp", .setSecret .signinCode []
  , .event (.setAnswer .ownerName zoe), .event (.setAnswer .ownerTz b!"Europe/Berlin")
  , .event (.setAnswer .aiProvider b!"openai-key"), .event (.setAnswer .monthlyLimit [])
  , .event (.setAnswer .setupPageOrigin b!"https://example.github.io")
  , .event (.setAnswer .namePrefix b!"k7m2qx")
  , .event (.setRelease release false), .event (.setRelease release true)
  , .event .checkToken, .event .loadCatalog, .event (.create b!"fsn1" b!"cx22" b!"suslik-ab12")
  , .event .tick, .event .delete, .event (.setLinuxServer b!" 203.0.113.7 ")
  , .event (.resume b!"4711" b!"suslik-ab12"), .event (.resume [] []), .event .sendLinuxAnswers
  , .event .renderCloudInit, .event (.serverShown ip), .event .sendSigninCode, .event .retry
  , .event .sendKeys, .setSecret .boxPassword b!"Box-pw.1234567", .event (.setBoxSshKey sshKey)
  , .event (.createStorageBox b!"suslik-ab12-backups" b!"fsn1"), .event (.getStorageBox b!"4242")
  , .event (.deleteStorageBox b!"4242"), .event (.createSpacesKey b!"suslik-ab12-backups")
  , .event .deleteSpacesKey, .event (.checkKey .anthropicKey), .event (.checkKey (.feature .fireflies))
  , .event (.pollRelay b!"0123456789abcdef0123456789abcdef"), .event .sendKeysLate
  , .setSecret (.feature .connectInApp) b!"telegram.whatsapp.google"
  , .event (.response 0xfedcba98 404 hetznerCreated), .event (.response 1 0 [])
  , .event (.netError 0x01020304) ]

#guard everyInput.all roundtrips
-- the tags, in order
#guard everyInput.map (fun i => (encodeInput i).head?) =
  [1, 1, 2, 3, 3, 3, 3, 3, 3, 4, 4, 4, 4, 4, 4, 5, 5, 6, 7, 8, 9, 10, 11, 12, 12, 13, 14, 15, 16, 17,
    18, 3, 4, 19, 20, 21, 22, 23, 24, 24, 25, 26, 3, 200, 200, 201].map some
-- exact layouts
#guard encodeInput (.event (.chooseCloud .digitalocean)) = [1, 2]
#guard encodeInput (.setSecret .setupCode b!"AB") = [3, 4, 2, 0, 0, 0, 65, 66]
#guard encodeInput (.event (.serverShown ip)) = [15, 203, 0, 113, 7]
#guard encodeInput (.event (.response 0x01020304 0x0506 b!"x")) = [200, 4, 3, 2, 1, 6, 5, 1, 0, 0, 0, 120]
#guard encodeInput (.event (.netError 258)) = [201, 2, 1, 0, 0]
#guard encodeInput (.event .renderCloudInit) = [14]
#guard encodeInput (.event (.setAnswer .namePrefix b!"k7m2")) = [4, 8, 4, 0, 0, 0, 107, 55, 109, 50]
#guard (encodeInput (.event (.setRelease release true))).getLast? = some 1
-- a secretSet event is written as an empty setSecret, which is not the event step sees
#guard encodeEvent (.secretSet .openaiKey) = [3, 3, 0, 0, 0, 0]
-- backups: the box password is secret 7; the server's ssh key goes as answer code 9 but is no answer
#guard encodeInput (.setSecret .boxPassword b!"x") = [3, 7, 1, 0, 0, 0, 120]
#guard (encodeInput (.event (.setBoxSshKey b!"k"))) = [4, 9, 1, 0, 0, 0, 107]
#guard decodeInput [4, 9, 1, 0, 0, 0, 107] matches some (.event (.setBoxSshKey _))
#guard encodeInput (.event (.createStorageBox b!"n" b!"hel1")) = [19, 1, 0, 0, 0, 110, 4, 0, 0, 0, 104, 101, 108, 49]
#guard encodeInput (.event .deleteSpacesKey) = [23]
#guard decodeInput [23] matches some (.event .deleteSpacesKey)
-- key checks name the secret by its setSecret code; the relay topic is bytes; the late keys round
#guard encodeInput (.event (.checkKey .openaiKey)) = [24, 3]
#guard decodeInput [24, 17] = none
#guard decodeInput [3, 17, 1, 0, 0, 0, 120] = none
#guard decodeInput [24, 99] |>.isNone
#guard decodeInput [24, 2, 0] |>.isNone
#guard encodeInput (.event (.pollRelay b!"ab")) = [25, 2, 0, 0, 0, 97, 98]
#guard encodeInput (.event .sendKeysLate) = [26]
-- CONNECT_IN_APP is secret 33
#guard encodeInput (.setSecret (.feature .connectInApp) b!"x") = [3, 33, 1, 0, 0, 0, 120]
-- the notes: a key check's status only; the relay's answer, capped
#guard encodeItem (.keyChecked 2 401) = [17, 2, 145, 1]
#guard encodeItem (.relay 200 b!"x") = [18, 200, 0, 1, 0, 0, 0, 120]
#guard decodeOutput (encodeOutput [.keyChecked 23 500, .relay 0 []]) matches some [.keyChecked 23 500, .relay 0 []]

-- malformed: unknown tags and codes, short fields, bytes left over
#guard decodeInput [] |>.isNone
#guard decodeInput [14, 0] |>.isNone
#guard decodeInput [19] |>.isNone
#guard decodeInput [18] matches some (.event .sendKeys)
#guard decodeInput [0] |>.isNone
#guard decodeInput [1, 3] |>.isNone
#guard decodeInput [1, 1, 0] |>.isNone
#guard decodeInput [3, 8, 0, 0, 0, 0] |>.isNone
#guard decodeInput [4, 10, 0, 0, 0, 0] |>.isNone
#guard decodeInput [3, 15, 0, 0, 0, 0] |>.isNone
#guard decodeInput [3, 34, 0, 0, 0, 0] |>.isNone
#guard decodeInput [24] |>.isNone
#guard decodeInput [20, 1, 0, 0, 0] |>.isNone
#guard decodeInput [3, 1, 2, 0, 0, 0, 97] |>.isNone
#guard decodeInput [5, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2] |>.isNone
#guard decodeInput [15, 1, 2, 3] |>.isNone
#guard decodeInput [200, 1, 0, 0, 0, 200] |>.isNone
#guard decodeInput [9, 0] |>.isNone

/-! ## Output -/

def rendered : Rendered :=
  ⟨7, .post, b!"https://api.hetzner.cloud/v1/servers", [(b!"Authorization", b!"Bearer t"), (b!"A", [])], b!"{}"⟩

def everyItem : List Item :=
  [ .request rendered, .request ⟨0, .get, [], [], []⟩, .request ⟨1, .delete, b!"u", [], []⟩
  , .tokenOk, .tokenRejected 401, .catalog 1 b!"{}", .catalog 2 []
  , .serverKnown b!"4711" b!"suslik-ab12" b!"203.0.113.7", .serverKnown [] [] []
  , .providerError 4 0 [], .providerError 11 502 b!"bad", .status 200 statusRunning, .deleted
  , .invalid b!"event", .ignored b!"no server", .answersAccepted, .posted 10 200
  , .cloudInit b!"#cloud-config\n", .cloudInit [], .serverStopped
  , .storageBox 13 201 b!"{\"storage_box\":{\"id\":42}}", .storageBox 14 0 [], .spacesKey 17 201 b!"{}"
  , .spacesKey 18 204 [] ]

#guard (decodeOutput (encodeOutput everyItem)).map encodeOutput = some (encodeOutput everyItem)
#guard (decodeOutput (encodeOutput [])).map List.length = some 0
#guard encodeOutput [.tokenOk, .deleted] = [2, 0, 0, 0, 2, 8]
#guard encodeOutput [.posted 10 0x0102] = [1, 0, 0, 0, 13, 10, 2, 1]
-- trailing bytes, a short item, an unknown kind
#guard decodeOutput (encodeOutput [.tokenOk] ++ [0]) |>.isNone
#guard decodeOutput [1, 0, 0, 0, 3, 1] |>.isNone
#guard decodeOutput [1, 0, 0, 0, 12] |>.isNone
#guard decodeOutput [1, 0, 0, 0, 15] |>.isNone
#guard encodeOutput [.serverStopped] = [1, 0, 0, 0, 14]
#guard (decodeOutput [1, 0, 0, 0, 14]).map encodeOutput = some [1, 0, 0, 0, 14]
#guard encodeOutput [.cloudInit b!"ab"] = [1, 0, 0, 0, 12, 2, 0, 0, 0, 97, 98]
#guard encodeOutput [.storageBox 14 0x0102 b!"a"] = [1, 0, 0, 0, 15, 14, 2, 1, 1, 0, 0, 0, 97]
#guard encodeOutput [.spacesKey 18 204 []] = [1, 0, 0, 0, 16, 18, 204, 0, 0, 0, 0, 0]
#guard decodeOutput [1, 0, 0, 0, 17] |>.isNone

/-! ## `stepBytes` -/

def runBytes (g : Gate) : List Input → Gate × List (List Item)
  | [] => (g, [])
  | i :: is =>
    let (g1, xs) := stepList g (encodeInput i)
    let (g2, rest) := runBytes g1 is
    (g2, xs :: rest)

def outs (is : List Input) : List (List Item) := (runBytes initGate is).2
def gateAfter (is : List Input) : Gate := (runBytes initGate is).1

def Item.isInvalid : Item → Bool | .invalid _ => true | _ => false
def Item.isRequest : Item → Bool | .request _ => true | _ => false
def Item.what : Item → Bytes | .invalid w => w | .ignored w => w | _ => []

def code52 : Bytes := List.replicate 26 65 ++ List.replicate 26 55   -- A…A7…7

-- R13: each secret kind's value is checked before it is stored
#guard secretOk .cloudToken b!"hcloud_A-1.b:2"
#guard !secretOk .cloudToken []
#guard !secretOk .cloudToken b!"a b"
#guard !secretOk .cloudToken b!"a\"b"
#guard !secretOk .anthropicKey b!"sk-ant\n"
#guard !secretOk .openaiKey "k\u00e9y".toUTF8.toList
#guard !secretOk .fetchToken b!"ghp/x"
#guard secretOk .setupCode code52
#guard !secretOk .setupCode (code52.drop 1)
#guard !secretOk .setupCode (49 :: code52.drop 1)       -- '1' is not base32
#guard !secretOk .setupCode (97 :: code52.drop 1)       -- nor is 'a'
#guard secretOk .signinCode b!"pasted#code_1.x-y"
#guard secretOk .signinCode (List.replicate 512 97)
#guard !secretOk .signinCode (List.replicate 513 97)
#guard !secretOk .signinCode []
#guard !secretOk .signinCode b!"a$b"

-- a refused secret gives one `invalid` and is not stored; step never sees it
#guard (outs [.setSecret .cloudToken b!"a b"]).map (·.map Item.what) = [[b!"cloud token"]]
#guard ((gateAfter [.setSecret .cloudToken b!"a b"]).σ.get .cloudToken).isNone
#guard (gateAfter [.setSecret .cloudToken b!"a b"]).s.haveSecret.isEmpty
#guard (gateAfter [.setSecret .cloudToken b!"tok"]).σ.get .cloudToken = some b!"tok"
#guard (gateAfter [.setSecret .cloudToken b!"tok"]).s.haveSecret.length = 1
-- a later value replaces the earlier one
#guard (gateAfter [.setSecret .cloudToken b!"t1", .setSecret .cloudToken b!"t2"]).σ.get .cloudToken
  = some b!"t2"
-- an undecodable event changes nothing and says so
#guard (stepList initGate [19]).2.map Item.what = [b!"event"]

-- the token goes out in the request, filled in by render
def tokenCheck : List Input :=
  [.event (.chooseCloud .hetzner), .setSecret .cloudToken b!"tok", .event .checkToken]
#guard match (outs tokenCheck).getLast? with
  | some [.request r] => r.url == b!"https://api.hetzner.cloud/v1/locations"
      && r.headers == [(b!"Authorization", b!"Bearer tok")]
  | _ => false
-- and the answer reaches step
#guard (outs (tokenCheck ++ [.event (.response 1 200 b!"{}")])).getLast?.map encodeItems
  = some (encodeItems [.tokenOk])

/-! ## The cloud-init, filled in for the page -/

def otherProvider : List Input :=
  [ .event .chooseLinux, .setSecret .setupCode code52, .setSecret .anthropicKey b!"sk-ant-x"
  , .event (.setAnswer .ownerName zoe), .event (.setAnswer .ownerTz b!"Europe/Berlin")
  , .event (.setAnswer .aiProvider b!"anthropic-key")
  , .event (.setAnswer .setupPageOrigin b!"https://example.github.io")
  , .event (.setAnswer .namePrefix b!"k7m2qx")
  , .event (.setRelease release false) ]

def Item.cloudInitText : Item → Option Bytes | .cloudInit t => some t | _ => none

-- one cloud-init item, no request; the secrets are filled in
#guard match (outs (otherProvider ++ [.event .renderCloudInit])).getLast? with
  | some [.cloudInit t] => b!"#cloud-config\nwrite_files:".isPrefixOf t
  | _ => false
-- exactly the bytes `render` gives the parts step returned
#guard ((outs (otherProvider ++ [.event .renderCloudInit])).getLast?.bind (·.head?)).bind Item.cloudInitText
  = (match step (gateAfter otherProvider).s .renderCloudInit with
     | (_, _, [.cloudInit ps]) => Part.renderList (gateAfter otherProvider).σ ps
     | _ => none)
-- the AI key's value is in it (base64 inside the answers file): not the parts' placeholder
#guard ((outs (otherProvider ++ [.event .renderCloudInit])).getLast?.bind (·.head?)).bind Item.cloudInitText
  ≠ ((outs ((otherProvider.filter (fun | .setSecret .anthropicKey _ => false | _ => true))
      ++ [.setSecret .anthropicKey b!"sk-ant-y", .event .renderCloudInit])).getLast?.bind (·.head?)).bind
      Item.cloudInitText
-- the gate is left as it was
#guard (gateAfter (otherProvider ++ [.event .renderCloudInit])).s.nextId = (gateAfter otherProvider).s.nextId

-- "More features" keys: codes 16-25, base64-style bytes allowed, nothing else
#guard FeatureKey.all.map (fun f => secretKindOf f.code) = FeatureKey.all.map (fun f => some (.feature f))
#guard secretOk (.feature .googleClientSecret) b!"GOCSPX-abc_DEF.1/2+3="
#guard secretOk (.feature .whatsappKey) (List.replicate 64 49)
#guard !secretOk (.feature .fireflies) []
#guard !secretOk (.feature .fireflies) b!"a b"
#guard !secretOk (.feature .fireflies) b!"a$b"
#guard !secretOk (.feature .fireflies) (List.replicate 513 97)

-- where backups go: codes 26-32
#guard [FeatureKey.backupKind, .backupSftpHost, .backupSftpUser].map FeatureKey.code = [30, 31, 32]
#guard secretOk (.feature .backupSftpHost) b!"u123456.your-storagebox.de"
#guard secretOk (.feature .backupKind) b!"storagebox"

/-! ## The Storage Box password -/

#guard secretOk .boxPassword b!"Abcdefghij1-"
#guard secretOk .boxPassword b!"aB3!xyzXYZ0123456789abcdefghijkl"
#guard !secretOk .boxPassword b!"Abcdefghi1-"                    -- 11 bytes
#guard !secretOk .boxPassword (b!"Ab1-" ++ List.replicate 125 97)  -- 129 bytes
#guard secretOk .boxPassword (b!"Ab1-" ++ List.replicate 124 97)
#guard !secretOk .boxPassword b!"abcdefghij1-"                   -- no upper case letter
#guard !secretOk .boxPassword b!"ABCDEFGHIJ1-"                   -- no lower case letter
#guard !secretOk .boxPassword b!"Abcdefghijk-"                   -- no digit
#guard !secretOk .boxPassword b!"Abcdefghijk1"                   -- no special
#guard !secretOk .boxPassword b!"Abcdefghij1\""                  -- a quote
#guard !secretOk .boxPassword b!"Abcdefghij1\\"                  -- a backslash
#guard !secretOk .boxPassword b!"Abcdefghij1$"                   -- `$`: valueOk refuses it
#guard !secretOk .boxPassword b!"Abcdefghij1 -"                  -- a space
#guard !secretOk .boxPassword b!"Abcdefghij1-\n"                 -- a newline

-- the password reaches the box create's body, and nothing else
def boxInputs : List Input :=
  [ .event (.chooseCloud .hetzner), .setSecret .cloudToken b!"tok"
  , .setSecret .boxPassword b!"Box-pw.1234567", .event (.setBoxSshKey sshKey)
  , .event (.createStorageBox b!"suslik-ab12-backups" b!"fsn1") ]
#guard match (outs boxInputs).getLast? with
  | some [.request r] => r.url == b!"https://api.hetzner.com/v1/storage_boxes" && r.method == .post
      && r.headers == [(b!"Authorization", b!"Bearer tok"), (b!"Content-Type", b!"application/json")]
      && r.body == b!"{\"name\":\"suslik-ab12-backups\",\"location\":\"fsn1\",\"storage_box_type\":\"bx11\",\"password\":\"Box-pw.1234567\",\"ssh_keys\":[\"" ++ sshKey ++ b!"\"],\"access_settings\":{\"ssh_enabled\":true,\"reachable_externally\":true,\"samba_enabled\":false,\"webdav_enabled\":false,\"zfs_enabled\":false},\"labels\":{\"suslik\":\"backup\"}}"
  | _ => false
