-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Encode

#guard base64 b!"foobar" = b!"Zm9vYmFy"
#guard base64 b!"fo" = b!"Zm8="
#guard jsonEscape b!"a\"b\\c\n" = b!"a\\\"b\\\\c\\u000a"
#guard (IPv4.parse b!"203.0.113.7" |>.map IPv4.dashed) = some b!"203-0-113-7"
#guard IPv4.parse b!"203.0.113.07" = none
#guard (IPv4.parse b!"192.168.1.2").map IPv4.isPublic = some false
#guard hostOf b!"https://203-0-113-7.sslip.io/setup/status" = some b!"203-0-113-7.sslip.io"
#guard hostOf b!"https://api.hetzner.cloud@evil.example/x" = none
-- answers: quotes and non-ASCII survive the installer's parser
#guard parseEnvModel (b!"OWNER_NAME=\"" ++ "Zoë O'Neil".toUTF8.toList ++ b!"\"\n")
        = [(b!"OWNER_NAME", "Zoë O'Neil".toUTF8.toList)]
#guard !valueOk "Zoë \"Z\"".toUTF8.toList

/-! ## Encoders -/

#guard base64 [] = []
#guard base64 b!"f" = b!"Zg=="
#guard base64 b!"foo" = b!"Zm9v"
#guard base64 [0xfb, 0xff, 0xfe] = b!"+//+"
#guard jsonEscape [0x7f, 0xc3, 0xab, 0x01] = [0x7f, 0xc3, 0xab] ++ b!"\\u0001"
#guard jsonEscape b!"\x1f" = b!"\\u001f"

/-! ## Addresses and hosts -/

#guard IPv4.parse b!"0.0.0.0" = some ⟨0, 0, 0, 0⟩
#guard IPv4.parse b!"255.255.255.255" = some ⟨255, 255, 255, 255⟩
#guard IPv4.parse b!"256.0.0.1" = none
#guard IPv4.parse b!"1.2.3" = none
#guard IPv4.parse b!"1.2.3.4.5" = none
#guard IPv4.parse b!" 1.2.3.4" = none
#guard IPv4.parse b!"1.2.3.4 " = none
#guard IPv4.parse b!"1..3.4" = none
#guard IPv4.parse b!"1.2.3.0012" = none
#guard (IPv4.parse b!"198.51.100.250").map IPv4.dashed = some b!"198-51-100-250"
#guard (IPv4.parse b!"203.0.113.7").map IPv4.isPublic = some true
#guard (IPv4.parse b!"198.51.100.1").map IPv4.isPublic = some true
#guard [b!"0.1.2.3", b!"10.0.0.1", b!"100.64.0.1", b!"100.127.255.255", b!"127.0.0.1",
        b!"169.254.1.1", b!"172.16.0.1", b!"172.31.255.255", b!"192.168.0.1",
        b!"224.0.0.1", b!"255.255.255.255"].all
          (fun s => (IPv4.parse s).map IPv4.isPublic == some false)
#guard [b!"100.63.0.1", b!"100.128.0.1", b!"172.15.0.1", b!"172.32.0.1", b!"169.253.0.1",
        b!"192.167.0.1", b!"223.255.255.255", b!"8.8.8.8"].all
          (fun s => (IPv4.parse s).map IPv4.isPublic == some true)

#guard hostOf b!"https://api.hetzner.cloud/v1/servers?name=x" = some b!"api.hetzner.cloud"
#guard hostOf b!"https://203-0-113-7.nip.io" = some b!"203-0-113-7.nip.io"
#guard hostOf b!"https://x.sslip.io#frag" = some b!"x.sslip.io"
#guard hostOf b!"http://api.hetzner.cloud/" = none
#guard hostOf b!"https://api.hetzner.cloud:443/" = none
#guard hostOf b!"https://api.hetzner.cloud\\evil.example/" = none
#guard hostOf b!"https://API.hetzner.cloud/" = none
#guard hostOf b!"https://api.hetzner%2ecloud/" = none
#guard hostOf b!"https:///api.hetzner.cloud/" = none
#guard hostOf b!"https://sslip.io./" = none
#guard hostOf b!"https://a..sslip.io/" = none
#guard hostOf b!"https://203.0.113.7/" = none
#guard hostOf b!"https://x.0x7f/" = none
#guard hostOf b!"https://api.hetzner.cloud\t/" = none

#guard PathOk b!"/v1/servers?name=suslik-1&x=y_z.-"
#guard !decide (PathOk b!"v1/servers")
#guard !decide (PathOk b!"/a b")
#guard !decide (PathOk b!"/a@b")
#guard !decide (PathOk [])

/-! ## Rendering -/

def σ : Secrets := ⟨fun
  | .cloudToken => some b!"tok"
  | .anthropicKey => some b!"sk-ant"
  | .openaiKey => some b!"sk-oa"
  | .setupCode => some b!"CODE"
  | .fetchToken => some b!"ghp"
  | .signinCode => none
  | .feature _ => none
  | .boxPassword => none⟩

def statusReq : Request :=
  ⟨7, .get, .server [] ⟨203, 0, 113, 7⟩ .sslip, b!"/setup/status",
   [(b!"X-Setup-Code", [.secret .setupCode])], []⟩

#guard statusReq.url = b!"https://203-0-113-7.sslip.io/setup/status"
#guard hostOf statusReq.url = some statusReq.dest.host
#guard statusReq.secrets == [.setupCode]
#guard (render σ statusReq).map (·.headers) = some [(b!"X-Setup-Code", b!"CODE")]
#guard (render σ statusReq).map (·.url) = some b!"https://203-0-113-7.sslip.io/setup/status"
-- with the install's name prefix
def prefixedReq : Request := { statusReq with dest := .server b!"k7m2qx" ⟨203, 0, 113, 7⟩ .nip }
#guard prefixedReq.url = b!"https://k7m2qx-203-0-113-7.nip.io/setup/status"
#guard hostOf prefixedReq.url = some prefixedReq.dest.host
#guard cspAllows connectSrc b!"https" prefixedReq.dest.host
-- a prefix byte outside [a-z0-9] is dropped, so every destination is a well-formed host
#guard (Dest.server b!"K7/m2:@q" ⟨203, 0, 113, 7⟩ .sslip).host = b!"7m2q-203-0-113-7.sslip.io"
#guard (Dest.server b!"/:@" ⟨203, 0, 113, 7⟩ .sslip).host = b!"203-0-113-7.sslip.io"
-- an unset secret: nothing is rendered
#guard (render σ { statusReq with body := [.jsonStr [.secret .signinCode]] }).isNone
#guard Part.renderList σ [.lit b!"{\"code\": \"", .jsonStr [.lit b!"a\"", .secret .setupCode], .lit b!"\"}"]
        = some b!"{\"code\": \"a\\\"CODE\"}"
#guard Part.renderList σ [.b64 [.lit b!"fo", .secret .setupCode]] = some (base64 b!"foCODE")
#guard (Part.b64 [.secret .cloudToken, .jsonStr [.secret .openaiKey]]).secrets
        == [.cloudToken, .openaiKey]

/-! ## Answers -/

def zoe : Bytes := "Zoë O'Neil".toUTF8.toList

def pub (provider : Bytes) : List (AnswerKey × Bytes) :=
  [ (.setupPageOrigin, b!"https://example.github.io"), (.aiProvider, provider)
  , (.ownerTz, b!"Europe/Berlin"), (.ownerName, zoe) ]

def renderAnswers (ps : List Part) : Option Bytes := Part.renderList σ ps

#guard renderAnswers (answersFile (pub b!"anthropic-key") true false)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"anthropic-key\"\nSETUP_PAGE_ORIGIN=\"https://example.github.io\"\nANTHROPIC_API_KEY=\"sk-ant\"\nOPENAI_API_KEY=\"sk-oa\"\n")
-- the keys are secrets, listed as such
#guard Part.secretsList (answersFile (pub b!"anthropic-key") false true) == [.anthropicKey, .fetchToken]
#guard Part.secretsList (answersFile (pub b!"openai-key") false false) == [.openaiKey]
#guard Part.secretsList (answersFile (pub b!"openai-key") true false) == [.openaiKey]
#guard Part.secretsList (answersFile (pub b!"claude-subscription") false false) == []
#guard Part.secretsList (answersFile (pub b!"chatgpt-subscription") true false) == [.openaiKey]
#guard Part.secretsList (linuxAnswersFile (pub b!"anthropic-key") true) == [.anthropicKey, .openaiKey]
-- Linux: no SETUP_PAGE_ORIGIN, no fetch token
#guard renderAnswers (linuxAnswersFile ((.monthlyLimit, b!"20") :: pub b!"openai-key") false)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"openai-key\"\nAI_MONTHLY_LIMIT_USD=\"20\"\nOPENAI_API_KEY=\"sk-oa\"\n")
#guard renderAnswers (linuxAnswersFile ((.importCap, b!"40/month") :: pub b!"openai-key") false)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"openai-key\"\nMEMORY_IMPORT_CAP=\"40/month\"\nOPENAI_API_KEY=\"sk-oa\"\n")
-- the name prefix: in the cloud-init's file, never in the Linux one
#guard renderAnswers (answersFile ((.namePrefix, b!"k7m2qx") :: pub b!"claude-subscription") false false)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"claude-subscription\"\nSETUP_PAGE_ORIGIN=\"https://example.github.io\"\nSUSLIK_NAME_PREFIX=\"k7m2qx\"\n")
#guard renderAnswers (linuxAnswersFile ((.namePrefix, b!"k7m2qx") :: pub b!"claude-subscription") false)
  = some (b!"OWNER_NAME=\"" ++ zoe ++ b!"\"\nOWNER_TZ=\"Europe/Berlin\"\nAI_PROVIDER=\"claude-subscription\"\n")
-- what the installer reads back from the rendered file
#guard (renderAnswers (answersFile (pub b!"anthropic-key") false true)).map parseEnvModel
  = some [ (b!"OWNER_NAME", zoe), (b!"OWNER_TZ", b!"Europe/Berlin")
         , (b!"AI_PROVIDER", b!"anthropic-key"), (b!"SETUP_PAGE_ORIGIN", b!"https://example.github.io")
         , (b!"ANTHROPIC_API_KEY", b!"sk-ant"), (b!"SUSLIK_FETCH_TOKEN", b!"ghp") ]

#guard valueOk zoe
#guard valueOk ("Zoë O’Neil".toUTF8.toList)           -- U+2019 is E2 80 99, not a line break
#guard !valueOk b!"a\nb" && !valueOk b!"a\rb" && !valueOk b!"a\x00b"
#guard !valueOk b!"a$b" && !valueOk b!"a\\b" && !valueOk b!"a`b" && !valueOk b!"a\"b"
#guard !valueOk b!"a\x0bb" && !valueOk b!"a\x0cb" && !valueOk b!"a\x1cb"
#guard !valueOk ("a b".toUTF8.toList) && !valueOk ("a b".toUTF8.toList)
#guard !valueOk ("a\u0085b".toUTF8.toList)
#guard ownerNameOk zoe && !ownerNameOk b!"Zoe, Jr" && !ownerNameOk b!"a=b"
#guard answerValueOk .ownerTz b!"a,b" && !answerValueOk .ownerName b!"a,b"
#guard KeyOk b!"OWNER_NAME" ∧ KeyOk b!"A1_B" ∧ ¬ KeyOk b!"1A" ∧ ¬ KeyOk b!"a" ∧ ¬ KeyOk []

-- the installer's reader on hand-written files
#guard parseEnvModel b!"A=1\r\nB= \" x \" \n# c\nlower=2\n=3\nC=\"\nD=\"\"\nE" =
  [(b!"A", b!"1"), (b!"B", b!" x "), (b!"C", b!"\""), (b!"D", [])]
#guard parseEnvModel b!"A=x\x0bB=y" = [(b!"A", b!"x"), (b!"B", b!"y")]
#guard parseEnvModel ("A=x B=y\u0085C=z".toUTF8.toList) = [(b!"A", b!"x"), (b!"B", b!"y"), (b!"C", b!"z")]
#guard parseEnvModel ("A=\"x’y\"".toUTF8.toList) = [(b!"A", "x’y".toUTF8.toList)]

/-! ## Release and cloud-config -/

def sha : Bytes := b!"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
def rel : Release :=
  ⟨b!"1.2.0", sha, b!"https://github.com/jagajaga/suslik/releases/download/v1.2.0/setup.sh"⟩

#guard releaseOk rel
#guard releaseOk { rel with version := b!"1.2.0-e2e.123", setupUrl := b!"https://api.github.com/repos/o/r/releases/assets/42?x=%20&y=1" }
#guard !releaseOk { rel with version := [] }
#guard !releaseOk { rel with version := b!"1 2" }
#guard !releaseOk { rel with version := b!"12345678901234567890123456789012345678901" }
#guard releaseOk { rel with version := b!"1234567890123456789012345678901234567890" }
#guard !releaseOk { rel with setupSha256 := sha.drop 1 }
#guard !releaseOk { rel with setupSha256 := b!"A" ++ sha.drop 1 }
#guard !releaseOk { rel with setupUrl := b!"https://github.com.evil.example/setup.sh" }
#guard !releaseOk { rel with setupUrl := b!"http://github.com/setup.sh" }
#guard !releaseOk { rel with setupUrl := b!"https://github.com/a'b" }
#guard !releaseOk { rel with setupUrl := b!"https://github.com/a b" }

def answers : List Part := [.lit b!"A=\"1\"\n", .secret .anthropicKey]

#guard Part.renderList σ (cloudConfig answers rel false) = some (
  b!"#cloud-config\nwrite_files:\n  - path: /etc/suslik/answers.env\n    permissions: \"0600\"\n    encoding: b64\n    content: "
  ++ base64 b!"A=\"1\"\nsk-ant"
  ++ b!"\nruncmd:\n  - [sh, -c, \"curl -fsSL --retry 3 'https://github.com/jagajaga/suslik/releases/download/v1.2.0/setup.sh' -o /root/suslik-setup.sh && echo '"
  ++ sha ++ b!"  /root/suslik-setup.sh' | sha256sum -c - && mkdir -p -m 0755 /run/sshd && SUSLIK_CLOUD_SERVER=1 sh /root/suslik-setup.sh CODE || { echo 'Suslik setup stopped before it could report to the setup page; switching this server off. Its log: /var/log/cloud-init-output.log'; poweroff; }\"]\nssh_pwauth: false\n")
#guard Part.renderList σ (cloudConfig answers rel true) = some (
  b!"#cloud-config\nwrite_files:\n  - path: /etc/suslik/answers.env\n    permissions: \"0600\"\n    encoding: b64\n    content: "
  ++ base64 b!"A=\"1\"\nsk-ant"
  ++ b!"\nruncmd:\n  - [sh, -c, \"curl -fsSL --retry 3 -H 'Authorization: Bearer ghp' -H 'Accept: application/octet-stream' 'https://github.com/jagajaga/suslik/releases/download/v1.2.0/setup.sh' -o /root/suslik-setup.sh && echo '"
  ++ sha ++ b!"  /root/suslik-setup.sh' | sha256sum -c - && mkdir -p -m 0755 /run/sshd && SUSLIK_CLOUD_SERVER=1 sh /root/suslik-setup.sh CODE || { echo 'Suslik setup stopped before it could report to the setup page; switching this server off. Its log: /var/log/cloud-init-output.log'; poweroff; }\"]\nssh_pwauth: false\n")
#guard Part.secretsList (cloudConfig answers rel true) == [.anthropicKey, .fetchToken, .setupCode]
#guard Part.secretsList (cloudConfig answers rel false) == [.anthropicKey, .setupCode]
