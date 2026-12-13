-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Machine
import Gate.Csp

/-!
# What the gate may send, and where (properties 1–3)

All three are statements about `step`, the gate's only entry point:

1. every request goes to the chosen provider's API, to the new server, to a key service's API
   (a key check) or, in Linux mode with no server, to the relay (`step_dest_allowed`), with a `PathOk` path (`step_paths_ok`, so `url_host` gives its URL's
   host), and every destination is one the page's `connect-src` allows (`gate_dest_in_csp`);
2. each secret goes only in requests to where it belongs (`step_secrets_placed`); with
   `render_noninterference`, a secret influences only the requests that list it;
3. the server's address comes only from the provider's answer to a pending create, get or
   find, or from the user's typed address (`server_from_provider_or_user`), and nothing goes
   to the server before the page has shown that address (`server_shown_before_request`, and
   `server_change_hides`: every change of the server hides it again); the mode is chosen once (`mode_fixed`) and
   a provider create is never sent while one is issued (`at_most_one_create`,
   `create_sets_flag`).

The proofs go through `Sent s s' r`: every request `step s e` emits is either a provider call
(`Provider.request`) in the cloud mode, or a server call (`serverRequest`) to the shown
address, with the facts each property needs. One lemma per event function shows that.
-/

def Dest.isServer : Dest → Bool
  | .server _ _ _ => true
  | _ => false

/-- A cloud provider's API (Hetzner's two, DigitalOcean's). -/
def Dest.isProvider : Dest → Bool
  | .provider _ => true
  | .hetznerApi => true
  | _ => false

/-- Property 1: the destinations the gate may contact in state `s`. A server destination is
its address: the name prefix and the wildcard service are free, as the services resolve every
such name to the address in it. -/
def MayContact (s : State) : Dest → Prop
  | .provider p => s.mode = .cloud p
  | .hetznerApi => s.mode = .cloud .hetzner
  | .server _ ip _ => ∃ srv, s.server = some srv ∧ srv.ip = some ip
  | .keyCheck _ => True
  | .relay => s.mode = .linux ∧ s.server = none

/-- Property 2: where each secret may go (in either mode: a cloud server may ask for its answers again). -/
def SecretKind.AllowedTo : SecretKind → Dest → Prop
  | .cloudToken,   d => (∃ p, d = .provider p) ∨ d = .hetznerApi
  | .fetchToken,   d => ∃ p, d = .provider p
  | .signinCode,   d => ∃ pre ip dom, d = .server pre ip dom
  | .anthropicKey, d => (∃ p, d = .provider p) ∨ (∃ pre ip dom, d = .server pre ip dom)
                          ∨ d = .keyCheck .anthropic
  | .openaiKey,    d => (∃ p, d = .provider p) ∨ (∃ pre ip dom, d = .server pre ip dom)
                          ∨ d = .keyCheck .openai
  | .setupCode,    d => (∃ p, d = .provider p) ∨ (∃ pre ip dom, d = .server pre ip dom)
  | .feature f,    d => (∃ pre ip dom, d = .server pre ip dom)
                          ∨ ∃ v, f.checkedAt = some v ∧ d = .keyCheck v
  | .boxPassword,  d => d = .hetznerApi

/-! ## Secrets in parts

The lemmas on what an answers file and a cloud-config hold are in `Gate.Encode`. -/

theorem aiKeys_mem {k : SecretKind} {p : Option Bytes} {w : Bool} (h : k ∈ aiKeys p w) :
    k = .anthropicKey ∨ k = .openaiKey := by
  unfold aiKeys at h
  cases w <;> rcases p with _ | p <;> simp only at h <;> (repeat' split at h) <;> simp_all

/-- A Linux server's answers carry only the AI keys. -/
theorem linuxAnswers_secrets {k : SecretKind} (pub w)
    (h : k ∈ Part.secretsList (linuxAnswersFile pub w)) : k = .anthropicKey ∨ k = .openaiKey := by
  have := (answerEntries_secrets _ _ _ _ h).1
  simp only [List.mem_append, Bool.false_eq_true, ↓reduceIte,
    List.not_mem_nil, or_false] at this
  exact aiKeys_mem this

/-! ## Requests -/

theorem request_dest (p : Provider) (id : UInt32) (c : Call) : (p.request id c).dest = .provider p := by
  cases c <;> rfl

theorem request_post (p : Provider) (id : UInt32) (c : Call) (h : (p.request id c).method = .post) :
    ∃ a, c = .create a := by
  cases c <;> simp_all [Provider.request, Call.method]

theorem request_secrets {k : SecretKind} (p : Provider) (id : UInt32) (c : Call)
    (h : k ∈ (p.request id c).secrets) :
    k = .cloudToken ∨ ∃ a, c = .create a ∧ k ∈ Part.secretsList a.userData := by
  cases c <;> cases p <;>
    simp_all [Provider.request, Request.secrets, headerSecrets, authHeader, createBody,
      Part.secretsList, Part.secrets]

theorem backupRequest_dest (id : UInt32) (c : BackupCall) : (c.request id).dest = c.dest := by
  cases c <;> rfl

theorem backupRequest_secrets {k : SecretKind} (id : UInt32) (c : BackupCall)
    (h : k ∈ (c.request id).secrets) :
    k = .cloudToken ∨ (k = .boxPassword ∧ c.dest = .hetznerApi) := by
  cases c <;>
    simp_all [BackupCall.request, Request.secrets, headerSecrets, authHeader, jsonHeader, boxBody,
      spacesKeyBody, Part.secretsList, Part.secrets, BackupCall.dest]

theorem backup_post (id : UInt32) (c : BackupCall) (h : (c.request id).method = .post) :
    (∃ a, c = .createBox a) ∨ ∃ n, c = .createSpacesKey n := by
  cases c <;> simp_all [BackupCall.request, BackupCall.method]

theorem backup_may (s : State) (c : BackupCall) (hm : s.mode = .cloud c.provider) :
    MayContact s c.dest := by
  cases c <;> exact hm

theorem keyRequest_dest (id : UInt32) (v : KeyService) : (v.request id).dest = .keyCheck v := by
  cases v <;> rfl

theorem keyRequest_secrets {k : SecretKind} (id : UInt32) (v : KeyService)
    (h : k ∈ (v.request id).secrets) : k = v.secret := by
  cases v <;>
    simp_all [KeyService.request, KeyService.secret, Request.secrets, headerSecrets,
      Part.secretsList, Part.secrets]

theorem keyRequest_path (id : UInt32) (v : KeyService) : PathOk (v.request id).path := by
  cases v <;> rfl

/-- The service's own key may go to its check. -/
theorem keyCheck_allowed (v : KeyService) : v.secret.AllowedTo (.keyCheck v) := by
  cases v
  · exact .inr (.inr rfl)
  · exact .inr (.inr rfl)
  all_goals exact .inr ⟨_, rfl, rfl⟩

theorem relayRequest_secrets (id : UInt32) (topic : Bytes) : (relayRequest id topic).secrets = [] := rfl

theorem serverRequest_dest (pre ip d id) (c : ServerCall) :
    (serverRequest pre ip d id c).dest = .server pre ip d := by
  cases c <;> rfl

theorem serverRequest_secrets {k : SecretKind} (pre ip d id) (c : ServerCall)
    (h : k ∈ (serverRequest pre ip d id c).secrets) :
    k = .setupCode ∨ k = .signinCode ∨ (∃ f, c = .answers f ∧ k ∈ Part.secretsList f)
      ∨ ∃ l f, c = .keys l f ∧ k ∈ Part.secretsList f := by
  cases c <;>
    simp_all [serverRequest, Request.secrets, headerSecrets, setupCodeHeader,
      Part.secretsList, Part.secrets]
  all_goals rcases h with h | h
  all_goals first | simp [h] | (cases ‹Bool› <;> simp [h])

theorem serverRequest_path (pre ip d id) (c : ServerCall) :
    PathOk (serverRequest pre ip d id c).path := by
  cases c <;> rfl

theorem pathOk_append (pre rest : Bytes) (hp : PathOk pre) (hr : ∀ x ∈ rest, isPathByte x = true) :
    PathOk (pre ++ rest) := by
  unfold PathOk pathOk at *
  cases pre with
  | nil => cases hp
  | cons c pre =>
    simp only [List.cons_append, Bool.and_eq_true, allBytes_eq_true, List.mem_append] at *
    exact ⟨hp.1, fun x hx => hx.elim (hp.2 x) (hr x)⟩

theorem digits_path (id : Bytes) (h : serverIdOk id = true) : ∀ x ∈ id, isPathByte x = true := by
  unfold serverIdOk at h
  split at h
  · cases h
  · simp only [Bool.and_eq_true, allBytes_eq_true] at h
    intro x hx
    have := h.2 x hx
    simp only [isPathByte, this, Bool.or_true, Bool.true_or]

theorem name_path (n : Bytes) (h : serverNameOk n = true) : ∀ x ∈ n, isPathByte x = true := by
  unfold serverNameOk at h
  split at h
  · rename_i rest hr
    rw [Bytes.stripPrefix_eq_some] at hr
    subst hr
    simp only [Bool.and_eq_true, allBytes_eq_true] at h
    intro x hx
    rcases List.mem_append.mp hx with hx | hx
    · have hl : ∀ y ∈ b!"suslik-", isPathByte y = true := by decide
      exact hl x hx
    · have := h.2 x hx
      simp only [Bool.or_eq_true] at this
      rcases this with h' | h' <;> simp [isPathByte, h']
  · cases h

theorem backupName_path (n : Bytes) (h : backupNameOk n = true) : ∀ x ∈ n, isPathByte x = true := by
  unfold backupNameOk at h
  split at h
  · rename_i rest hr
    rw [Bytes.stripPrefix_eq_some] at hr
    subst hr
    simp only [Bool.and_eq_true, allBytes_eq_true] at h
    intro x hx
    rcases List.mem_append.mp hx with hx | hx
    · have hl : ∀ y ∈ b!"suslik-", isPathByte y = true := by decide
      exact hl x hx
    · have := h.2 x hx
      simp only [Bool.or_eq_true] at this
      rcases this with (h' | h') | h' <;> simp [isPathByte, h']
  · cases h

theorem accessKey_path (k : Bytes) (h : accessKeyOk k = true) : ∀ x ∈ k, isPathByte x = true := by
  unfold accessKeyOk at h
  split at h
  · cases h
  · simp only [Bool.and_eq_true, allBytes_eq_true] at h
    intro x hx
    have := h.2 x hx
    simp only [Bool.or_eq_true] at this
    rcases this with (h' | h') | h'
    · simp only [isUpper, Bool.and_eq_true] at h'
      simp [isPathByte, h'.1, h'.2]
    · simp [isPathByte, h']
    · simp [isPathByte, h']

theorem topic_path (t : Bytes) (h : relayTopicOk t = true) : ∀ x ∈ t, isPathByte x = true := by
  simp only [relayTopicOk, Bool.and_eq_true, allBytes_eq_true] at h
  intro x hx
  have := h.2 x hx
  simp only [Bool.or_eq_true, Bool.and_eq_true] at this
  rcases this with h' | ⟨h1, h2⟩
  · simp [isPathByte, h']
  · simp only [isPathByte, isLower, Bool.or_eq_true, Bool.and_eq_true, decide_eq_true_eq]
    repeat left
    simp only [decide_eq_true_eq] at h1 h2
    refine ⟨h1, ?_⟩
    rw [UInt8.le_iff_toNat_le] at h2 ⊢
    have : (102 : UInt8).toNat = 102 := rfl
    have : (122 : UInt8).toNat = 122 := rfl
    omega

theorem relayRequest_path (id : UInt32) (t : Bytes) (h : relayTopicOk t = true) :
    PathOk (relayRequest id t).path := by
  simp only [relayRequest, Lst.append_eq]
  rw [← List.append_assoc]
  exact pathOk_append _ _ (pathOk_append _ _ rfl (topic_path t h)) (by decide)

theorem backup_path_ok (c : BackupCall) (h : c.ok = true) : PathOk c.path := by
  cases c <;> simp only [BackupCall.ok, Bool.and_eq_true] at h <;> simp only [BackupCall.path, Lst.append_eq]
  all_goals first
    | rfl
    | exact pathOk_append _ _ rfl (digits_path _ h)
    | exact pathOk_append _ _ rfl (backupName_path _ h)
    | exact pathOk_append _ _ rfl (accessKey_path _ h)

theorem backupRequest_path (id : UInt32) (c : BackupCall) (h : c.ok = true) :
    PathOk (c.request id).path := by
  cases c <;> exact backup_path_ok _ h

theorem call_path_ok (p : Provider) (c : Call) (h : c.ok = true) : PathOk (c.path p) := by
  cases p <;> cases c <;> simp only [Call.ok] at h <;> simp only [Call.path, Lst.append_eq]
  all_goals first
    | rfl
    | exact pathOk_append _ _ rfl (digits_path _ h)
    | exact pathOk_append _ _ rfl (name_path _ h)

theorem request_path (p : Provider) (id : UInt32) (c : Call) (h : c.ok = true) :
    PathOk (p.request id c).path := by
  cases c <;> exact call_path_ok p _ h

/-! ## Every request is a provider call or a call to the shown server -/

/-- What a request `step s e = (s', …)` emits looks like. -/
inductive Sent (s s' : State) : Request → Prop
  | provider (p : Provider) (id : UInt32) (c : Call)
      (hm : s.mode = .cloud p) (hm' : s'.mode = .cloud p) (hok : c.ok = true)
      (hsec : ∀ a, c = .create a → ∀ k ∈ Part.secretsList a.userData,
        k ≠ .signinCode ∧ (∀ x, k ≠ .feature x) ∧ k ≠ .boxPassword)
      (hcreate : ∀ a, c = .create a → s.createIssued = false ∧ s'.createIssued = true) :
      Sent s s' (p.request id c)
  | backup (id : UInt32) (c : BackupCall)
      (hm : s.mode = .cloud c.provider) (hm' : s'.mode = .cloud c.provider) (hok : c.ok = true)
      (hbox : ∀ a, c = .createBox a → s.boxIssued = false ∧ s'.boxIssued = true)
      (hkey : ∀ n, c = .createSpacesKey n → s.spacesKeyIssued = false ∧ s'.spacesKeyIssued = true)
      (hown : ∀ x, (c = .getBox x ∨ c = .deleteBox x) → s.boxId = some x)
      (hownKey : ∀ x, c = .deleteSpacesKey x → s.spacesKeyId = some x) :
      Sent s s' (c.request id)
  | server (pre : Bytes) (ip : IPv4) (d : ServerDomain) (id : UInt32) (c : ServerCall) (srv : ServerRef)
      (hshown : s.serverShown = true) (hsrv : s.server = some srv) (hip : srv.ip = some ip)
      (hsame : s'.server = s.server)
      (hans : ∀ f, c = .answers f → ∀ k ∈ Part.secretsList f, k = .anthropicKey ∨ k = .openaiKey)
      (hkeys : ∀ l f, c = .keys l f → ∀ k ∈ Part.secretsList f, ∃ x, k = .feature x) :
      Sent s s' (serverRequest pre ip d id c)
  | keyCheck (id : UInt32) (v : KeyService) : Sent s s' (v.request id)
  | relay (id : UInt32) (topic : Bytes) (hm' : s'.mode = .linux) (hsrv' : s'.server = none)
      (hok : relayTopicOk topic = true) :
      Sent s s' (relayRequest id topic)

def AllSent (s : State) (o : Out) : Prop := ∀ r ∈ o.2.1, Sent s o.1 r

theorem Sent.mono {s t u : State} {r : Request} (h : Sent s t r) (hm : u.mode = t.mode)
    (hc : u.createIssued = t.createIssued) (hs : u.server = t.server)
    (hb : u.boxIssued = t.boxIssued) (hk : u.spacesKeyIssued = t.spacesKeyIssued) : Sent s u r := by
  cases h with
  | provider p id c hm₀ hm' hok hsec hcreate =>
    exact .provider p id c hm₀ (hm.trans hm') hok hsec
      (fun a ha => ⟨(hcreate a ha).1, hc.trans (hcreate a ha).2⟩)
  | backup id c hm₀ hm' hok hbox hkey hown hownKey =>
    exact .backup id c hm₀ (hm.trans hm') hok
      (fun a ha => ⟨(hbox a ha).1, hb.trans (hbox a ha).2⟩)
      (fun n hn => ⟨(hkey n hn).1, hk.trans (hkey n hn).2⟩) hown hownKey
  | server pre ip d id c srv hshown hsrv hip hsame hans hkeys =>
    exact .server pre ip d id c srv hshown hsrv hip (hs.trans hsame)
      hans hkeys
  | keyCheck id v => exact .keyCheck id v
  | relay id t hm' hsrv' hok => exact .relay id t (hm.trans hm') (hs.trans hsrv') hok

theorem allSent_nil (s t : State) (ns : List Note) : AllSent s (t, [], ns) := by
  intro r hr; cases hr

theorem sendProvider_state (t : State) (p : Provider) (c : Call) :
    (sendProvider t p c).1.mode = t.mode ∧ (sendProvider t p c).1.createIssued = t.createIssued
      ∧ (sendProvider t p c).1.server = t.server ∧ (sendProvider t p c).1.boxIssued = t.boxIssued
      ∧ (sendProvider t p c).1.spacesKeyIssued = t.spacesKeyIssued := by
  unfold sendProvider; split <;> simp [refuse]

theorem sendProvider_sent (s t : State) (p : Provider) (c : Call)
    (hm : s.mode = .cloud p) (htm : t.mode = s.mode)
    (hsec : ∀ a, c = .create a → ∀ k ∈ Part.secretsList a.userData,
      k ≠ .signinCode ∧ (∀ x, k ≠ .feature x) ∧ k ≠ .boxPassword)
    (hcreate : ∀ a, c = .create a → s.createIssued = false ∧ t.createIssued = true) :
    AllSent s (sendProvider t p c) := by
  unfold sendProvider
  split
  · rename_i hok
    intro r hr
    simp only [List.mem_singleton] at hr
    subst hr
    exact .provider p _ c hm (htm.trans hm) hok hsec hcreate
  · exact allSent_nil _ _ _

/-- For a call other than a create. -/
theorem sendProvider_sent' (s t : State) (p : Provider) (c : Call)
    (hm : s.mode = .cloud p) (htm : t.mode = s.mode) (hc : ∀ a, c ≠ .create a) :
    AllSent s (sendProvider t p c) :=
  sendProvider_sent s t p c hm htm (fun a h => absurd h (hc a)) (fun a h => absurd h (hc a))

theorem sendBackup_sent (s t : State) (c : BackupCall)
    (hm : s.mode = .cloud c.provider) (htm : t.mode = s.mode)
    (hbox : ∀ a, c = .createBox a → s.boxIssued = false ∧ t.boxIssued = true)
    (hkey : ∀ n, c = .createSpacesKey n → s.spacesKeyIssued = false ∧ t.spacesKeyIssued = true)
    (hown : ∀ x, (c = .getBox x ∨ c = .deleteBox x) → s.boxId = some x)
    (hownKey : ∀ x, c = .deleteSpacesKey x → s.spacesKeyId = some x) :
    AllSent s (sendBackup t c) := by
  unfold sendBackup
  split
  · rename_i hok
    intro r hr
    simp only [List.mem_singleton] at hr
    subst hr
    exact .backup _ c hm (htm.trans hm) hok hbox hkey hown hownKey
  · exact allSent_nil _ _ _

theorem shownIp_some {s : State} {ip : IPv4} (h : shownIp s = some ip) :
    s.serverShown = true ∧ ∃ srv, s.server = some srv ∧ srv.ip = some ip := by
  unfold shownIp at h
  split at h
  · rename_i hc
    simp only [Bool.and_eq_true] at hc
    split at h
    · exact ⟨hc.1, _, ‹_›, h⟩
    · cases h
  · cases h

theorem sendServer_sent (s : State) (ip : IPv4) (c : ServerCall) (u : State)
    (hip : shownIp s = some ip) (hu : u.server = s.server)
    (hans : ∀ f, c = .answers f → ∀ k ∈ Part.secretsList f, k = .anthropicKey ∨ k = .openaiKey)
    (hkeys : ∀ l f, c = .keys l f → ∀ k ∈ Part.secretsList f, ∃ x, k = .feature x) :
    ∀ r ∈ (sendServer s ip c).2, Sent s u r := by
  obtain ⟨hshown, srv, hsrv, hsip⟩ := shownIp_some hip
  intro r hr
  simp only [sendServer, List.mem_singleton] at hr
  subst hr
  exact .server _ ip _ _ c srv hshown hsrv hsip hu hans hkeys

/-! ## Per event -/

theorem onCheckToken_sent (s : State) : AllSent s (onCheckToken s) := by
  unfold onCheckToken
  split
  · split
    · exact sendProvider_sent' _ _ _ _ ‹_› rfl (by intro a h; cases h)
    · exact allSent_nil _ _ _
  · exact allSent_nil _ _ _

theorem onLoadCatalog_sent (s : State) : AllSent s (onLoadCatalog s) := by
  unfold onLoadCatalog
  split
  · rename_i p hm
    split
    · have h1 := sendProvider_sent' s s p .catalogA hm rfl (by intro a h; cases h)
      have hs1 := sendProvider_state s p .catalogA
      have h2 := sendProvider_sent' s (sendProvider s p .catalogA).1 p .catalogB hm hs1.1
        (by intro a h; cases h)
      have hs2 := sendProvider_state (sendProvider s p .catalogA).1 p .catalogB
      intro r hr
      simp only [Lst.append_eq, List.mem_append] at hr
      rcases hr with hr | hr
      · exact (h1 r hr).mono hs2.1 hs2.2.1 hs2.2.2.1 hs2.2.2.2.1 hs2.2.2.2.2
      · exact h2 r hr
    · exact allSent_nil _ _ _
  · exact allSent_nil _ _ _

theorem userData_secrets (s : State) (r : Release) :
    ∀ k ∈ Part.secretsList (userData s r),
      k ≠ .signinCode ∧ (∀ x, k ≠ .feature x) ∧ k ≠ .boxPassword :=
  fun _ hk => ⟨(cloudConfig_secrets _ _ _ _ _ hk).1, cloudConfig_no_feature _ _ _ _ _ hk,
    cloudConfig_no_box _ _ _ _ _ hk⟩

theorem onCreate_sent (s : State) (region size name : Bytes) :
    AllSent s (onCreate s region size name) := by
  unfold onCreate
  split
  · rename_i p hm
    split
    · exact allSent_nil _ _ _
    · rename_i hci
      split
      · dsimp only
        split
        · refine sendProvider_sent _ _ _ _ hm rfl ?_ ?_
          · intro a ha k hk
            cases ha
            exact userData_secrets s _ k hk
          · intro a _
            exact ⟨by simpa using hci, rfl⟩
        · exact allSent_nil _ _ _
      · exact allSent_nil _ _ _
      · exact allSent_nil _ _ _
  · exact allSent_nil _ _ _

theorem pollProvider_sent (s : State) (p : Provider) (hm : s.mode = .cloud p) :
    AllSent s (pollProvider s p) := by
  unfold pollProvider
  repeat' split
  all_goals first
    | exact allSent_nil _ _ _
    | exact sendProvider_sent' _ _ _ _ hm rfl (by intro a h; cases h)

theorem pollPower_state (t : State) (p : Provider) :
    (pollPower t p).1.mode = t.mode ∧ (pollPower t p).1.createIssued = t.createIssued
      ∧ (pollPower t p).1.server = t.server ∧ (pollPower t p).1.boxIssued = t.boxIssued
      ∧ (pollPower t p).1.spacesKeyIssued = t.spacesKeyIssued := by
  unfold pollPower
  repeat' split
  all_goals first | exact ⟨rfl, rfl, rfl, rfl, rfl⟩ | exact sendProvider_state _ _ _

theorem pollPower_sent (s t : State) (p : Provider) (hm : s.mode = .cloud p) (htm : t.mode = s.mode) :
    AllSent s (pollPower t p) := by
  unfold pollPower
  repeat' split
  all_goals first
    | exact allSent_nil _ _ _
    | exact sendProvider_sent' _ _ _ _ hm htm (by intro a h; cases h)

theorem pollStatus_sent (s : State) (ip : IPv4) (hip : shownIp s = some ip) :
    AllSent s (pollStatus s ip) := by
  unfold pollStatus
  intro r hr
  dsimp only [sendServer] at hr ⊢
  exact sendServer_sent s ip .status _ hip (by rfl) (by intro f h; cases h) (by intro _ _ h; cases h) r hr

theorem pollStatus_state (s : State) (ip : IPv4) :
    (pollStatus s ip).1.mode = s.mode ∧ (pollStatus s ip).1.createIssued = s.createIssued
      ∧ (pollStatus s ip).1.server = s.server := by
  simp [pollStatus, sendServer]

theorem tickCloud_sent (s : State) (ip : IPv4) (p : Provider) (hip : shownIp s = some ip)
    (hm : s.mode = .cloud p) : AllSent s (tickCloud s ip p) := by
  have h1 := pollStatus_sent s ip hip
  have hs1 := pollStatus_state s ip
  have h2 := pollPower_sent s (pollStatus s ip).1 p hm hs1.1
  have hs2 := pollPower_state (pollStatus s ip).1 p
  intro r hr
  simp only [tickCloud, Lst.append_eq, List.mem_append] at hr ⊢
  rcases hr with hr | hr
  · exact (h1 r hr).mono hs2.1 hs2.2.1 hs2.2.2.1 hs2.2.2.2.1 hs2.2.2.2.2
  · exact h2 r hr

theorem onTick_sent (s : State) : AllSent s (onTick s) := by
  unfold onTick
  split
  · rename_i ip hip
    split
    · exact tickCloud_sent s ip _ hip ‹_›
    · exact pollStatus_sent s ip hip
  · split
    · exact pollProvider_sent s _ ‹_›
    · exact allSent_nil _ _ _

theorem onDelete_sent (s : State) : AllSent s (onDelete s) := by
  unfold onDelete
  split
  · split
    · exact sendProvider_sent' _ _ _ _ ‹_› rfl (by intro a h; cases h)
    · exact allSent_nil _ _ _
  · exact allSent_nil _ _ _

theorem onResume_sent (s : State) (id name : Bytes) : AllSent s (onResume s id name) := by
  unfold onResume
  split
  · repeat' split
    all_goals first
      | exact allSent_nil _ _ _
      | exact sendProvider_sent' _ _ _ _ ‹_› rfl (by intro a h; cases h)
  · exact allSent_nil _ _ _

theorem onSendLinuxAnswers_sent (s : State) : AllSent s (onSendLinuxAnswers s) := by
  unfold onSendLinuxAnswers
  split
  · exact allSent_nil _ _ _
  · split
    · exact allSent_nil _ _ _
    · split
      · exact allSent_nil _ _ _
      · split
        · rename_i ip hip
          intro r hr
          exact sendServer_sent s ip _ _ hip (by rfl)
            (fun f hf => by
              cases hf
              exact fun k hk => linuxAnswers_secrets _ _ hk) (by intro _ _ h; cases h) r hr
        · exact allSent_nil _ _ _

theorem onSendSigninCode_sent (s : State) : AllSent s (onSendSigninCode s) := by
  unfold onSendSigninCode
  split
  · exact allSent_nil _ _ _
  · split
    · rename_i ip hip
      intro r hr
      exact sendServer_sent s ip .signin _ hip (by rfl) (by intro f h; cases h) (by intro _ _ h; cases h) r hr
    · exact allSent_nil _ _ _

theorem onRetry_sent (s : State) : AllSent s (onRetry s) := by
  unfold onRetry
  split
  · rename_i ip hip
    intro r hr
    exact sendServer_sent s ip .retry _ hip (by rfl) (by intro f h; cases h) (by intro _ _ h; cases h) r hr
  · exact allSent_nil _ _ _

theorem onSendKeys_sent (s : State) : AllSent s (onSendKeys s) := by
  unfold onSendKeys
  split
  · exact allSent_nil _ _ _
  · split
    · rename_i ip hip
      intro r hr
      exact sendServer_sent s ip _ _ hip (by rfl) (by intro f h; cases h)
        (fun l f hf => by cases hf; exact fun k hk => keysFile_secrets _ hk) r hr
    · exact allSent_nil _ _ _

theorem onSendKeysLate_sent (s : State) : AllSent s (onSendKeysLate s) := by
  unfold onSendKeysLate
  split
  · exact allSent_nil _ _ _
  · split
    · rename_i ip hip
      intro r hr
      exact sendServer_sent s ip _ _ hip (by rfl) (by intro f h; cases h)
        (fun l f hf => by cases hf; exact fun k hk => keysFile_secrets _ hk) r hr
    · exact allSent_nil _ _ _

theorem onCheckKey_sent (s : State) (k : SecretKind) : AllSent s (onCheckKey s k) := by
  unfold onCheckKey sendOther
  (repeat' split) <;> first
    | exact allSent_nil _ _ _
    | (intro r hr; simp only [List.mem_singleton] at hr; subst hr; exact .keyCheck _ _)

theorem onPollRelay_sent (s : State) (topic : Bytes) : AllSent s (onPollRelay s topic) := by
  unfold onPollRelay sendOther
  (repeat' split) <;> first
    | exact allSent_nil _ _ _
    | (intro r hr; simp only [List.mem_singleton] at hr; subst hr
       exact .relay _ _ ‹_› ‹_› (by simpa using ‹¬(!relayTopicOk topic) = true›))

theorem onCreateStorageBox_sent (s : State) (name location : Bytes) :
    AllSent s (onCreateStorageBox s name location) := by
  unfold onCreateStorageBox
  dsimp only
  (repeat' split) <;> first
    | exact allSent_nil _ _ _
    | (refine sendBackup_sent _ _ _ ?_ rfl ?_ ?_ ?_ ?_ <;> intros <;> simp_all [BackupCall.provider])

theorem onGetStorageBox_sent (s : State) (id : Bytes) : AllSent s (onGetStorageBox s id) := by
  unfold onGetStorageBox
  (repeat' split) <;> first
    | exact allSent_nil _ _ _
    | (refine sendBackup_sent _ _ _ ?_ rfl ?_ ?_ ?_ ?_ <;> intros <;> simp_all [BackupCall.provider])

theorem onDeleteStorageBox_sent (s : State) (id : Bytes) : AllSent s (onDeleteStorageBox s id) := by
  unfold onDeleteStorageBox
  (repeat' split) <;> first
    | exact allSent_nil _ _ _
    | (refine sendBackup_sent _ _ _ ?_ rfl ?_ ?_ ?_ ?_ <;> intros <;> simp_all [BackupCall.provider])

theorem onCreateSpacesKey_sent (s : State) (name : Bytes) : AllSent s (onCreateSpacesKey s name) := by
  unfold onCreateSpacesKey
  (repeat' split) <;> first
    | exact allSent_nil _ _ _
    | (refine sendBackup_sent _ _ _ ?_ rfl ?_ ?_ ?_ ?_ <;> intros <;> simp_all [BackupCall.provider])

theorem onDeleteSpacesKey_sent (s : State) : AllSent s (onDeleteSpacesKey s) := by
  unfold onDeleteSpacesKey
  (repeat' split) <;> first
    | exact allSent_nil _ _ _
    | (refine sendBackup_sent _ _ _ ?_ rfl ?_ ?_ ?_ ?_ <;> intros <;> simp_all [BackupCall.provider])

theorem takePending_some {s s1 : State} {id : UInt32} {op : Op} {d : Option ServerDomain}
    (h : takePending s id = some (s1, op, d)) :
    lookupOp id s.pending = some op ∧ s1.mode = s.mode ∧ s1.server = s.server
      ∧ s1.createIssued = s.createIssued ∧ s1.serverShown = s.serverShown
      ∧ s1.createdName = s.createdName := by
  unfold takePending at h
  split at h
  · cases h; simp_all
  · cases h

theorem onResponse_nil (s : State) (op : Op) (d : Option ServerDomain) (st : UInt16) (body : Bytes) :
    (onResponse s op d st body).2.1 = [] := by
  unfold onResponse onStatusResponse onServerResponse onDeleteResponse onBoxResponse onSpacesResponse ignore
  cases op <;> simp only <;> repeat' split
  all_goals rfl

theorem onResponseEvent_sent (s : State) (id : UInt32) (st : UInt16) (body : Bytes) :
    AllSent s (onResponseEvent s id st body) := by
  unfold onResponseEvent
  split
  · intro r hr
    rw [onResponse_nil] at hr
    cases hr
  · exact allSent_nil _ _ _

theorem onNetErrorEvent_sent (s : State) (id : UInt32) : AllSent s (onNetErrorEvent s id) := by
  unfold onNetErrorEvent
  split
  · rename_i s1 op d ht
    obtain ⟨_, hm1, -, -, -, -⟩ := takePending_some ht
    unfold onNetError
    split
    all_goals try exact allSent_nil _ _ _
    · split
      · rename_i hm
        have h := sendBackup_sent s s1 (.findBox s1.boxName) (hm1 ▸ hm) hm1
          (by intro a h; cases h) (by intro a h; cases h) (by intro a h; simp at h)
          (by intro a h; cases h)
        intro r hr
        exact h r hr
      · exact allSent_nil _ _ _
    · split
      · rename_i p hm
        have h := sendProvider_sent' s s1 p (.findServer s1.createdName) (hm1 ▸ hm) hm1
          (by intro a h; cases h)
        intro r hr
        exact h r hr
      · exact allSent_nil _ _ _
  · exact allSent_nil _ _ _

theorem step_sent (s : State) (e : Event) : AllSent s (step s e) := by
  cases e
  all_goals first
    | exact onCheckToken_sent s
    | exact onLoadCatalog_sent s
    | exact onCreate_sent s _ _ _
    | exact onTick_sent s
    | exact onDelete_sent s
    | exact onResume_sent s _ _
    | exact onSendLinuxAnswers_sent s
    | exact onSendSigninCode_sent s
    | exact onRetry_sent s
    | exact onSendKeys_sent s
    | exact onSendKeysLate_sent s
    | exact onCheckKey_sent s _
    | exact onPollRelay_sent s _
    | exact onCreateStorageBox_sent s _ _
    | exact onGetStorageBox_sent s _
    | exact onDeleteStorageBox_sent s _
    | exact onCreateSpacesKey_sent s _
    | exact onDeleteSpacesKey_sent s
    | exact onResponseEvent_sent s _ _ _
    | exact onNetErrorEvent_sent s _
    | skip
  all_goals
    simp only [step, onChooseCloud, onChooseLinux, onSecretSet, onSetAnswer, onSetRelease,
      onSetLinuxServer, onServerShown, onRenderCloudInit, onSetBoxSshKey, ignore, refuse]
    repeat' split
    all_goals exact allSent_nil _ _ _

/-! ## Property 1 -/

variable {s s' : State} {e : Event} {rs : List Request} {ns : List Note}

theorem sent_of_step (h : step s e = (s', rs, ns)) : ∀ r ∈ rs, Sent s s' r := by
  have := step_sent s e
  rw [h] at this
  exact this

theorem step_dest_allowed (h : step s e = (s', rs, ns)) : ∀ r ∈ rs, MayContact s' r.dest := by
  intro r hr
  cases sent_of_step h r hr with
  | provider p id c _ hm' => rw [request_dest]; exact hm'
  | backup id c _ hm' => rw [backupRequest_dest]; exact backup_may s' c hm'
  | server pre ip d id c srv _ hsrv hip hsame =>
    rw [serverRequest_dest]; exact ⟨srv, hsame.trans hsrv, hip⟩
  | keyCheck id v => rw [keyRequest_dest]; trivial
  | relay id t hm' hsrv' => exact ⟨hm', hsrv'⟩

theorem step_paths_ok (h : step s e = (s', rs, ns)) : ∀ r ∈ rs, PathOk r.path := by
  intro r hr
  cases sent_of_step h r hr with
  | provider p id c _ _ hok => exact request_path p id c hok
  | backup id c _ _ hok => exact backupRequest_path id c hok
  | server pre ip d id c => exact serverRequest_path pre ip d id c
  | keyCheck id v => exact keyRequest_path id v
  | relay id t _ _ hok => exact relayRequest_path id t hok

theorem gate_dest_in_csp (d : Dest) : cspAllows connectSrc b!"https" d.host = true := by
  rw [csp_iff_allowlist]
  cases d with
  | provider p =>
    cases p
    · exact ⟨⟨providerHost .hetzner, false⟩, by simp [allowlist], by rfl⟩
    · exact ⟨⟨providerHost .digitalocean, false⟩, by simp [allowlist], by rfl⟩
  | hetznerApi => exact ⟨⟨hetznerApiHost, false⟩, by simp [allowlist], by rfl⟩
  | keyCheck v =>
    cases v
    · exact ⟨⟨keyServiceHost .anthropic, false⟩, by simp [allowlist], by rfl⟩
    · exact ⟨⟨keyServiceHost .openai, false⟩, by simp [allowlist], by rfl⟩
    · exact ⟨⟨keyServiceHost .elevenlabs, false⟩, by simp [allowlist], by rfl⟩
    · exact ⟨⟨keyServiceHost .deepseek, false⟩, by simp [allowlist], by rfl⟩
    · exact ⟨⟨keyServiceHost .fireflies, false⟩, by simp [allowlist], by rfl⟩
  | relay => exact ⟨⟨relayHost, false⟩, by simp [allowlist], by rfl⟩
  | server pre ip dom =>
    have hm : ∀ r : HostRule, r.wildcard = true → r.host = serverSuffix dom →
        r.matches (Dest.server pre ip dom).host = true := by
      intro r hw hh
      have : Bytes.stripSuffix (Lst.append b!"." r.host) (Dest.server pre ip dom).host
          = some (prefixLabel pre ++ ip.dashed) := by
        rw [Bytes.stripSuffix_eq_some, hh]; simp [Dest.host]
      simp only [HostRule.matches, hw, ↓reduceIte, this]
      cases hd : prefixLabel pre ++ ip.dashed with
      | nil => exact absurd hd (serverLabel_ok pre ip).1
      | cons => rfl
    cases dom
    · exact ⟨_, by simp [allowlist], hm ⟨serverSuffix .sslip, true⟩ rfl rfl⟩
    · exact ⟨_, by simp [allowlist], hm ⟨serverSuffix .nip, true⟩ rfl rfl⟩

/-! ## Property 2 -/

theorem allowed_provider (k : SecretKind) (p : Provider)
    (hk : k ≠ .signinCode ∧ (∀ x, k ≠ .feature x) ∧ k ≠ .boxPassword) : k.AllowedTo (.provider p) := by
  cases k <;> simp_all [SecretKind.AllowedTo]
  all_goals exact .inl ⟨p, rfl⟩

theorem step_secrets_placed (h : step s e = (s', rs, ns)) :
    ∀ r ∈ rs, ∀ k ∈ r.secrets, k.AllowedTo r.dest := by
  intro r hr k hk
  cases sent_of_step h r hr with
  | provider p id c _ _ _ hsec =>
    rw [request_dest]
    apply allowed_provider
    rcases request_secrets p id c hk with rfl | ⟨a, rfl, ha⟩
    · exact ⟨by decide, fun x => by simp, by decide⟩
    · exact hsec a rfl k ha
  | backup id c =>
    rw [backupRequest_dest]
    rcases backupRequest_secrets id c hk with rfl | ⟨rfl, hd⟩
    · show (∃ p, c.dest = .provider p) ∨ c.dest = .hetznerApi
      cases c <;> simp [BackupCall.dest]
    · exact hd
  | server pre ip d id c srv _ _ _ _ hans hkeys =>
    rw [serverRequest_dest]
    rcases serverRequest_secrets pre ip d id c hk with rfl | rfl | ⟨f, rfl, hf⟩ | ⟨l, f, rfl, hf⟩
    · exact .inr ⟨pre, ip, d, rfl⟩
    · exact ⟨pre, ip, d, rfl⟩
    · rcases hans f rfl k hf with rfl | rfl
      · exact .inr (.inl ⟨pre, ip, d, rfl⟩)
      · exact .inr (.inl ⟨pre, ip, d, rfl⟩)
    · obtain ⟨x, rfl⟩ := hkeys l f rfl k hf
      exact .inl ⟨pre, ip, d, rfl⟩
  | keyCheck id v =>
    rw [keyRequest_dest, keyRequest_secrets id v hk]
    exact keyCheck_allowed v
  | relay id t =>
    rw [relayRequest_secrets] at hk
    cases hk

/-- The relay poll carries no secret: the request lists none, so no secret can change a byte of
it (`render_noninterference`). -/
theorem relay_no_secret (h : step s e = (s', rs, ns)) : ∀ r ∈ rs, r.dest = .relay → r.secrets = [] := by
  intro r hr hd
  cases sent_of_step h r hr with
  | provider p id c => rw [request_dest] at hd; cases hd
  | backup id c => rw [backupRequest_dest] at hd; cases c <;> cases hd
  | server pre ip d id c => rw [serverRequest_dest] at hd; cases hd
  | keyCheck id v => rw [keyRequest_dest] at hd; cases hd
  | relay id t => exact relayRequest_secrets id t

/-! ## Property 3 -/

theorem server_shown_before_request (h : step s e = (s', rs, ns)) :
    ∀ r ∈ rs, r.dest.isServer → s.serverShown = true ∧ s'.server = s.server := by
  intro r hr hd
  cases sent_of_step h r hr with
  | provider p id c => rw [request_dest] at hd; cases hd
  | backup id c => rw [backupRequest_dest] at hd; cases c <;> cases hd
  | server pre ip d id c srv hshown _ _ hsame => exact ⟨hshown, hsame⟩
  | keyCheck id v => rw [keyRequest_dest] at hd; cases hd
  | relay id t => cases hd

/-! ## Creates: each thing the gate makes, made at most once at a time -/

/-- What the gate makes at a provider: the server, a Storage Box, a Spaces key. -/
inductive Resource
  | server
  | storageBox
  | spacesKey
  deriving DecidableEq

/-- Whether a create of `k` is issued. -/
def State.issued (s : State) : Resource → Bool
  | .server => s.createIssued
  | .storageBox => s.boxIssued
  | .spacesKey => s.spacesKeyIssued

/-- What a request makes, read from its method, host and path alone: a `POST` of a server
(`/v1/servers`, `/v2/droplets`) or a Spaces key (`/v2/spaces/keys`) to a provider's API, or of a
Storage Box (`/v1/storage_boxes`) to Hetzner's. -/
noncomputable def Request.creates (r : Request) : Option Resource :=
  if r.method = .post then
    match r.dest with
    | .provider _ =>
      if r.path = b!"/v1/servers" ∨ r.path = b!"/v2/droplets" then some .server
      else if r.path = b!"/v2/spaces/keys" then some .spacesKey
      else none
    | .hetznerApi => if r.path = b!"/v1/storage_boxes" then some .storageBox else none
    | _ => none
  else none

/-- What a provider call makes. -/
def Call.creates : Call → Option Resource
  | .create _ => some .server
  | _ => none

/-- What a backup call makes. -/
def BackupCall.creates : BackupCall → Option Resource
  | .createBox _ => some .storageBox
  | .createSpacesKey _ => some .spacesKey
  | _ => none

theorem provider_creates (p : Provider) (id : UInt32) (c : Call) :
    (p.request id c).creates = c.creates := by
  cases c <;> cases p <;> simp [Request.creates, Provider.request, Call.method, Call.path, Call.creates]

theorem backup_creates (id : UInt32) (c : BackupCall) : (c.request id).creates = c.creates := by
  cases c <;> simp [Request.creates, BackupCall.request, BackupCall.method, BackupCall.path,
    BackupCall.dest, BackupCall.creates]

theorem server_creates (pre ip d id) (c : ServerCall) :
    (serverRequest pre ip d id c).creates = none := by
  cases c <;> simp [Request.creates, serverRequest]

theorem key_creates (id : UInt32) (v : KeyService) : (v.request id).creates = none := by
  cases v <;> simp [Request.creates, KeyService.request]

theorem relay_creates (id : UInt32) (t : Bytes) : (relayRequest id t).creates = none := by
  simp [Request.creates, relayRequest]

/-- While a create of `k` is issued (the server, a Storage Box, a Spaces key), `step` sends no
request that creates another `k`. -/
theorem at_most_one_create (k : Resource) (hc : s.issued k = true) :
    ∀ r ∈ (step s e).2.1, r.creates ≠ some k := by
  intro r hr hk
  cases step_sent s e r hr with
  | provider p id c _ _ _ _ hcreate =>
    rw [provider_creates] at hk
    cases c <;> simp only [Call.creates, reduceCtorEq, Option.some.injEq] at hk
    subst hk
    simp [State.issued, (hcreate _ rfl).1] at hc
  | backup id c _ _ _ hbox hkey =>
    rw [backup_creates] at hk
    cases c <;> simp only [BackupCall.creates, reduceCtorEq, Option.some.injEq] at hk <;> subst hk
    · simp [State.issued, (hbox _ rfl).1] at hc
    · simp [State.issued, (hkey _ rfl).1] at hc
  | server pre ip d id c => rw [server_creates] at hk; cases hk
  | keyCheck id v => rw [key_creates] at hk; cases hk
  | relay id t => rw [relay_creates] at hk; cases hk

/-- A request that creates `k` marks the create of `k` issued. -/
theorem create_sets_flag (h : step s e = (s', rs, ns)) (r : Request) (hr : r ∈ rs) (k : Resource)
    (hk : r.creates = some k) : s'.issued k = true := by
  cases sent_of_step h r hr with
  | provider p id c _ _ _ _ hcreate =>
    rw [provider_creates] at hk
    cases c <;> simp only [Call.creates, reduceCtorEq, Option.some.injEq] at hk
    subst hk
    exact (hcreate _ rfl).2
  | backup id c _ _ _ hbox hkey =>
    rw [backup_creates] at hk
    cases c <;> simp only [BackupCall.creates, reduceCtorEq, Option.some.injEq] at hk <;> subst hk
    · exact (hbox _ rfl).2
    · exact (hkey _ rfl).2
  | server pre ip d id c => rw [server_creates] at hk; cases hk
  | keyCheck id v => rw [key_creates] at hk; cases hk
  | relay id t => rw [relay_creates] at hk; cases hk

/-- Every `POST` `step` sends to a provider is a create (so `at_most_one_create` covers every
one): the server, a Storage Box or a Spaces key. -/
theorem post_is_create (h : step s e = (s', rs, ns)) :
    ∀ r ∈ rs, r.method = .post → r.dest.isProvider → r.creates.isSome := by
  intro r hr hp hd
  cases sent_of_step h r hr with
  | provider p id c =>
    obtain ⟨a, rfl⟩ := request_post p id c hp
    rw [provider_creates]; rfl
  | backup id c =>
    rw [backup_creates]
    rcases backup_post id c hp with ⟨a, rfl⟩ | ⟨n, rfl⟩ <;> rfl
  | server pre ip d id c => rw [serverRequest_dest] at hd; cases hd
  | keyCheck id v => rw [keyRequest_dest] at hd; cases hd
  | relay id t => cases hd

/-! ## Backups: only the gate's own box and key -/

/-- A request to read or delete a Storage Box (`/v1/storage_boxes/<id>` at Hetzner's API) names
the box the gate made (`boxId`, read from the provider's answer to its own create:
`backup_ids_from_provider`), and a request to delete a Spaces key (`/v2/spaces/keys/<key>`) the
key it made. -/
theorem backup_targets_own (h : step s e = (s', rs, ns)) : ∀ r ∈ rs,
    (∀ x, r.dest = .hetznerApi → r.path = b!"/v1/storage_boxes/" ++ x → s.boxId = some x) ∧
    (∀ x, r.dest = .provider .digitalocean → r.path = b!"/v2/spaces/keys/" ++ x →
      s.spacesKeyId = some x) := by
  intro r hr
  cases sent_of_step h r hr with
  | provider p id c =>
    refine ⟨fun x hd _ => (by rw [request_dest] at hd; cases hd), fun x _ hp => ?_⟩
    exfalso
    cases c <;> cases p <;> simp [Provider.request, Call.path, Call.method] at hp
  | backup id c _ _ _ _ _ hown hownKey =>
    refine ⟨fun x hd hp => ?_, fun x hd hp => ?_⟩
    · cases c <;> simp [BackupCall.request, BackupCall.path, BackupCall.dest] at hp hd
      · exact hown x (.inl (by rw [hp]))
      · exact hown x (.inr (by rw [hp]))
    · cases c <;> simp [BackupCall.request, BackupCall.path, BackupCall.dest] at hp hd
      exact hownKey x (by rw [hp])
  | server pre ip d id c =>
    exact ⟨fun x hd _ => (by rw [serverRequest_dest] at hd; cases hd),
      fun x hd _ => (by rw [serverRequest_dest] at hd; cases hd)⟩
  | keyCheck id v =>
    exact ⟨fun x hd _ => (by rw [keyRequest_dest] at hd; cases hd),
      fun x hd _ => (by rw [keyRequest_dest] at hd; cases hd)⟩
  | relay id t => exact ⟨fun x hd _ => (by cases hd), fun x hd _ => (by cases hd)⟩


/-! ## The mode and the server change only where the event says -/

theorem setServer_state (t : State) (srv : ServerRef) (pre : Bytes) (d : ServerDomain) :
    (setServer t srv pre d).1.mode = t.mode ∧
      ((setServer t srv pre d).1.server = t.server ∨ (setServer t srv pre d).1.server = some srv) := by
  unfold setServer
  split
  · split
    · exact ⟨rfl, .inl rfl⟩
    · exact ⟨rfl, .inl rfl⟩
  · exact ⟨rfl, .inr rfl⟩

/-- The mode and the server after an event other than a choice of mode, the user's typed
address, and a response. -/
def Keeps (s : State) (o : Out) : Prop := o.1.mode = s.mode ∧ o.1.server = s.server

theorem onTick_keeps (s : State) : Keeps s (onTick s) := by
  unfold onTick
  split
  · rename_i ip _
    split
    · rename_i p _
      have h1 := pollStatus_state s ip
      have h2 := pollPower_state (pollStatus s ip).1 p
      exact ⟨h2.1.trans h1.1, h2.2.2.1.trans h1.2.2⟩
    · have h1 := pollStatus_state s ip
      exact ⟨h1.1, h1.2.2⟩
  · split
    · unfold pollProvider
      repeat' split
      all_goals first
        | exact ⟨rfl, rfl⟩
        | exact ⟨(sendProvider_state _ _ _).1, (sendProvider_state _ _ _).2.2.1⟩
    · exact ⟨rfl, rfl⟩

theorem keeps_step (s : State) (e : Event)
    (he : ∀ p, e ≠ .chooseCloud p) (hl : e ≠ .chooseLinux) (hx : ∀ t, e ≠ .setLinuxServer t)
    (hr : ∀ id st body, e ≠ .response id st body) : Keeps s (step s e) := by
  cases e
  case chooseCloud p => exact absurd rfl (he p)
  case chooseLinux => exact absurd rfl hl
  case setLinuxServer t => exact absurd rfl (hx t)
  case response id st body => exact absurd rfl (hr id st body)
  case netError id =>
    simp only [step, onNetErrorEvent]
    split
    · rename_i s1 op d ht
      have := takePending_some ht
      unfold onNetError
      simp only [Keeps, sendProvider, sendBackup]
      (repeat' split) <;> simp_all [refuse]
    · simp [Keeps, ignore]
  case tick => exact onTick_keeps s
  -- The others, each by its function's cases.
  all_goals
    unfold step onSecretSet onSetAnswer onSetRelease onCheckToken onLoadCatalog onCreate
      onDelete onResume onSendLinuxAnswers onServerShown onSendSigninCode
      onRetry onRenderCloudInit onSendKeys onSendKeysLate onSetBoxSshKey onCreateStorageBox onGetStorageBox
      onDeleteStorageBox onCreateSpacesKey onDeleteSpacesKey onCheckKey onPollRelay
    simp only [Keeps, sendProvider, sendServer, sendBackup, sendOther, ignore, refuse]
    (repeat' split) <;> simp_all

theorem onResponse_mode (s : State) (op : Op) (d : Option ServerDomain) (st : UInt16) (body : Bytes) :
    (onResponse s op d st body).1.mode = s.mode := by
  unfold onResponse onStatusResponse onServerResponse onDeleteResponse onBoxResponse onSpacesResponse
  cases op <;> simp only <;> (repeat' split) <;> simp_all [ignore, setServer_state]

theorem onServerResponse_server (t : State) (p : Provider) (op : Op) (st : UInt16) (body : Bytes) :
    (onServerResponse t p op st body).1.server = t.server ∨
      (onServerResponse t p op st body).1.server = p.parseFor op t.createdName body := by
  unfold onServerResponse
  split
  · split
    · rename_i srv hsrv
      rcases (setServer_state t srv _ .sslip).2 with h | h
      · exact .inl h
      · exact .inr (h.trans hsrv.symm)
    · exact .inl rfl
  · refine .inl ?_
    split <;> (try split) <;> rfl

/-- After a response the server is unchanged, gone (a delete), or the one the provider's answer
to a pending create, get or find describes. -/
theorem onResponse_server (s : State) (op : Op) (d : Option ServerDomain) (st : UInt16) (body : Bytes) :
    (onResponse s op d st body).1.server = s.server ∨ (onResponse s op d st body).1.server = none ∨
      ∃ p, s.mode = .cloud p ∧ op ∈ [.create, .getServer, .findServer] ∧
        (onResponse s op d st body).1.server = p.parseFor op s.createdName body := by
  cases op
  case status => exact .inl (by simp only [onResponse, onStatusResponse]; split <;> (try split) <;> rfl)
  case linuxAnswers => exact .inl (by simp only [onResponse]; split <;> rfl)
  case signinCode => exact .inl rfl
  case retry => exact .inl rfl
  case keys => exact .inl rfl
  case keysLate => exact .inl rfl
  case keyCheck v => exact .inl rfl
  case relay => exact .inl rfl
  case createBox | getBox | findBox | deleteBox | createSpacesKey | deleteSpacesKey =>
    exact .inl (by simp only [onResponse, onBoxResponse, onSpacesResponse] <;> (repeat' split) <;> rfl)
  case delete =>
    simp only [onResponse]
    split
    · simp only [onDeleteResponse]
      split
      · exact .inr (.inl rfl)
      · exact .inl rfl
    · exact .inl rfl
  case checkToken | catalogA | catalogB =>
    refine .inl ?_
    simp only [onResponse]
    split <;> (repeat' split) <;> rfl
  all_goals
    simp only [onResponse]
    split
    · rename_i p hm
      rcases onServerResponse_server s p _ st body with h | h
      · exact .inl h
      · exact .inr (.inr ⟨p, hm, by simp, h⟩)
    · exact .inl rfl

theorem onSetLinuxServer_state (s : State) (text : Bytes) :
    (onSetLinuxServer s text).1.mode = s.mode ∧
      ((onSetLinuxServer s text).1.server = s.server ∨ s.mode = .linux) := by
  unfold onSetLinuxServer
  split
  · rename_i hm
    split
    · split
      · split
        · exact ⟨(setServer_state _ _ _ _).1, .inr hm⟩
        · exact ⟨rfl, .inl rfl⟩
      · exact ⟨rfl, .inl rfl⟩
    · exact ⟨rfl, .inl rfl⟩
  · exact ⟨rfl, .inl rfl⟩

theorem lookupOp_mem {id : UInt32} {op : Op} :
    ∀ {l : List (UInt32 × Op)}, lookupOp id l = some op → (id, op) ∈ l
  | [], h => by cases h
  | (i, o) :: rest, h => by
    simp only [lookupOp] at h
    split at h
    · rename_i hi
      cases h
      subst hi
      exact List.mem_cons_self ..
    · exact List.mem_cons_of_mem _ (lookupOp_mem h)

theorem mode_fixed (h : s.mode ≠ .none) : (step s e).1.mode = s.mode := by
  cases e
  case chooseCloud p =>
    cases hm : s.mode with
    | none => exact absurd hm h
    | _ => simp [step, onChooseCloud, hm, ignore]
  case chooseLinux =>
    cases hm : s.mode with
    | none => exact absurd hm h
    | _ => simp [step, onChooseLinux, hm, ignore]
  case setLinuxServer t => exact (onSetLinuxServer_state s t).1
  case response id st body =>
    simp only [step, onResponseEvent]
    split
    · rename_i s1 op d ht
      rw [onResponse_mode]
      exact (takePending_some ht).2.1
    · rfl
  all_goals exact (keeps_step s _ (by intro _ h; cases h) (by intro h; cases h)
    (by intro _ h; cases h) (by intro _ _ _ h; cases h)).1

theorem server_from_provider_or_user (h : step s e = (s', rs, ns))
    (hne : s'.server ≠ s.server) (hs : s'.server.isSome) :
    (∃ p id st body op, s.mode = .cloud p ∧ e = .response id st body ∧ (id, op) ∈ s.pending ∧
      op ∈ [.create, .getServer, .findServer] ∧ s'.server = p.parseFor op s.createdName body) ∨
    (∃ text, s.mode = .linux ∧ e = .setLinuxServer text) := by
  have hs' : s' = (step s e).1 := by rw [h]
  subst hs'
  cases e
  case chooseCloud p =>
    exact absurd (by simp only [step, onChooseCloud]; split <;> rfl) hne
  case chooseLinux =>
    exact absurd (by simp only [step, onChooseLinux]; split <;> rfl) hne
  case setLinuxServer text =>
    rcases (onSetLinuxServer_state s text).2 with h' | hm
    · exact absurd h' hne
    · exact .inr ⟨text, hm, rfl⟩
  case response id st body =>
    simp only [step, onResponseEvent] at hne hs ⊢
    cases ht : takePending s id with
    | none => simp only [ht, ignore] at hne; exact absurd rfl hne
    | some x =>
      obtain ⟨s1, op, d⟩ := x
      simp only [ht] at hne hs ⊢
      obtain ⟨hl, hm1, hs1, -, -, hn1⟩ := takePending_some ht
      rcases onResponse_server s1 op d st body with h' | h' | ⟨p, hm, hop, h'⟩
      · exact absurd (h'.trans hs1) hne
      · rw [h'] at hs; cases hs
      · exact .inl ⟨p, id, st, body, op, hm1 ▸ hm, rfl, lookupOp_mem hl, hop, hn1 ▸ h'⟩
  all_goals exact absurd (keeps_step s _ (by intro _ h; cases h) (by intro h; cases h)
    (by intro _ h; cases h) (by intro _ _ _ h; cases h)).2 hne

/-! ## Every change of the server hides it again -/

theorem onResponse_hides (s : State) (op : Op) (d : Option ServerDomain) (st : UInt16) (body : Bytes) :
    (onResponse s op d st body).1.server = s.server ∨ (onResponse s op d st body).1.serverShown = false := by
  cases op <;>
    simp only [onResponse, onStatusResponse, onServerResponse, onDeleteResponse, onBoxResponse,
      onSpacesResponse, setServer, ignore] <;>
    (repeat' split) <;> simp_all

theorem onSetLinuxServer_hides (s : State) (text : Bytes) :
    (onSetLinuxServer s text).1.server = s.server ∨ (onSetLinuxServer s text).1.serverShown = false := by
  simp only [onSetLinuxServer, setServer, ignore, refuse]
  (repeat' split) <;> simp_all

/-- With `server_shown_before_request`: a request goes only to a server whose address the page
has shown since the server last changed. -/
theorem server_change_hides (h : step s e = (s', rs, ns)) (hne : s'.server ≠ s.server) :
    s'.serverShown = false := by
  have hs' : s' = (step s e).1 := by rw [h]
  subst hs'
  cases e
  case chooseCloud p =>
    exact absurd (by simp only [step, onChooseCloud]; split <;> rfl) hne
  case chooseLinux =>
    exact absurd (by simp only [step, onChooseLinux]; split <;> rfl) hne
  case setLinuxServer text =>
    rcases onSetLinuxServer_hides s text with h' | h'
    · exact absurd h' hne
    · exact h'
  case response id st body =>
    simp only [step, onResponseEvent] at hne ⊢
    cases ht : takePending s id with
    | none => simp only [ht, ignore] at hne; exact absurd rfl hne
    | some x =>
      obtain ⟨s1, op, d⟩ := x
      simp only [ht] at hne ⊢
      obtain ⟨-, -, hs1, -⟩ := takePending_some ht
      rcases onResponse_hides s1 op d st body with h' | h'
      · exact absurd (h'.trans hs1) hne
      · exact h'
  all_goals exact absurd (keeps_step s _ (by intro _ h; cases h) (by intro h; cases h)
    (by intro _ h; cases h) (by intro _ _ _ h; cases h)).2 hne

/-! ## Backups: the ids come only from the provider's answers -/

/-- The box and Spaces key ids after an event, each unchanged or cleared. -/
def KeepsIds (s : State) (o : Out) : Prop :=
  (o.1.boxId = s.boxId ∨ o.1.boxId = none) ∧ (o.1.spacesKeyId = s.spacesKeyId ∨ o.1.spacesKeyId = none)

theorem takePending_ids {s s1 : State} {id : UInt32} {op : Op} {d : Option ServerDomain}
    (h : takePending s id = some (s1, op, d)) :
    s1.boxId = s.boxId ∧ s1.boxName = s.boxName ∧ s1.spacesKeyId = s.spacesKeyId := by
  unfold takePending at h
  split at h
  · cases h; simp
  · cases h

theorem sendProvider_ids (t : State) (p : Provider) (c : Call) :
    (sendProvider t p c).1.boxId = t.boxId ∧ (sendProvider t p c).1.spacesKeyId = t.spacesKeyId := by
  unfold sendProvider; split <;> simp [refuse]

theorem pollStatus_ids (s : State) (ip : IPv4) :
    (pollStatus s ip).1.boxId = s.boxId ∧ (pollStatus s ip).1.spacesKeyId = s.spacesKeyId := by
  simp [pollStatus, sendServer]

theorem pollPower_ids (t : State) (p : Provider) :
    (pollPower t p).1.boxId = t.boxId ∧ (pollPower t p).1.spacesKeyId = t.spacesKeyId := by
  unfold pollPower
  repeat' split
  all_goals first | exact ⟨rfl, rfl⟩ | exact sendProvider_ids _ _ _

theorem pollProvider_ids (t : State) (p : Provider) :
    (pollProvider t p).1.boxId = t.boxId ∧ (pollProvider t p).1.spacesKeyId = t.spacesKeyId := by
  unfold pollProvider
  repeat' split
  all_goals first | exact ⟨rfl, rfl⟩ | exact sendProvider_ids _ _ _

theorem onTick_ids (s : State) : (onTick s).1.boxId = s.boxId ∧ (onTick s).1.spacesKeyId = s.spacesKeyId := by
  unfold onTick
  split
  · rename_i ip _
    split
    · rename_i p _
      have h1 := pollStatus_ids s ip
      have h2 := pollPower_ids (pollStatus s ip).1 p
      exact ⟨h2.1.trans h1.1, h2.2.trans h1.2⟩
    · exact pollStatus_ids s _
  · split
    · exact pollProvider_ids s _
    · exact ⟨rfl, rfl⟩

theorem keepsIds_step (s : State) (e : Event) (hr : ∀ id st body, e ≠ .response id st body) :
    KeepsIds s (step s e) := by
  cases e
  case response id st body => exact absurd rfl (hr id st body)
  case tick => exact ⟨.inl (onTick_ids s).1, .inl (onTick_ids s).2⟩
  case netError id =>
    simp only [step, onNetErrorEvent]
    split
    · rename_i s1 op d ht
      have := takePending_ids ht
      unfold onNetError
      simp only [KeepsIds, sendProvider, sendBackup]
      (repeat' split) <;> simp_all [refuse]
    · simp [KeepsIds, ignore]
  all_goals
    unfold step onChooseCloud onChooseLinux onSecretSet onSetAnswer onSetRelease onCheckToken
      onLoadCatalog onCreate onTick tickCloud pollStatus pollPower pollProvider onDelete onSetLinuxServer
      setServer onResume onSendLinuxAnswers onServerShown onSendSigninCode onRetry onRenderCloudInit
      onSendKeys onSendKeysLate onSetBoxSshKey onCreateStorageBox onGetStorageBox onDeleteStorageBox
      onCreateSpacesKey onDeleteSpacesKey onCheckKey onPollRelay
    simp only [KeepsIds, sendProvider, sendServer, sendBackup, sendOther, ignore, refuse]
    (repeat' split) <;> simp_all

theorem onResponse_ids (s : State) (op : Op) (d : Option ServerDomain) (st : UInt16) (body : Bytes) :
    ((onResponse s op d st body).1.boxId = s.boxId ∨ (onResponse s op d st body).1.boxId = none ∨
      (op = .createBox ∧ (onResponse s op d st body).1.boxId = parseBoxId body) ∨
      (op = .findBox ∧ (onResponse s op d st body).1.boxId = findBoxId s.boxName body)) ∧
    ((onResponse s op d st body).1.spacesKeyId = s.spacesKeyId ∨
      (onResponse s op d st body).1.spacesKeyId = none ∨
      (op = .createSpacesKey ∧ (onResponse s op d st body).1.spacesKeyId = parseSpacesKey body)) := by
  cases op <;>
    simp only [onResponse, onStatusResponse, onServerResponse, onDeleteResponse, onBoxResponse,
      onSpacesResponse, setServer, ignore] <;>
    (repeat' split) <;> simp_all

/-- The box the gate reads and deletes (`backup_targets_own`) is one the provider's answer to the
gate's own pending create, or to its lookup by the create's name, describes; the Spaces key it
deletes, one the answer to its own pending create describes. -/
theorem backup_ids_from_provider (h : step s e = (s', rs, ns)) :
    (∀ x, s'.boxId = some x → s.boxId ≠ some x →
      ∃ id st body op, e = .response id st body ∧ (id, op) ∈ s.pending ∧
        ((op = .createBox ∧ parseBoxId body = some x) ∨
          (op = .findBox ∧ findBoxId s.boxName body = some x))) ∧
    (∀ x, s'.spacesKeyId = some x → s.spacesKeyId ≠ some x →
      ∃ id st body, e = .response id st body ∧ (id, .createSpacesKey) ∈ s.pending ∧
        parseSpacesKey body = some x) := by
  have hs' : s' = (step s e).1 := by rw [h]
  subst hs'
  by_cases hresp : ∃ id st body, e = .response id st body
  · obtain ⟨id, st, body, rfl⟩ := hresp
    simp only [step, onResponseEvent]
    cases ht : takePending s id with
    | none =>
      simp only [ignore]
      exact ⟨fun x h1 h2 => absurd h1 h2, fun x h1 h2 => absurd h1 h2⟩
    | some t =>
      obtain ⟨s1, op, d⟩ := t
      simp only
      obtain ⟨hb, hn, hk⟩ := takePending_ids ht
      have hl := lookupOp_mem (takePending_some ht).1
      obtain ⟨h1, h2⟩ := onResponse_ids s1 op d st body
      refine ⟨fun x hx hne => ?_, fun x hx hne => ?_⟩
      · rcases h1 with h1 | h1 | ⟨rfl, h1⟩ | ⟨rfl, h1⟩
        · exact absurd (hb ▸ h1 ▸ hx) hne
        · rw [h1] at hx; cases hx
        · exact ⟨id, st, body, _, rfl, hl, .inl ⟨rfl, h1 ▸ hx⟩⟩
        · exact ⟨id, st, body, _, rfl, hl, .inr ⟨rfl, hn ▸ h1 ▸ hx⟩⟩
      · rcases h2 with h2 | h2 | ⟨rfl, h2⟩
        · exact absurd (hk ▸ h2 ▸ hx) hne
        · rw [h2] at hx; cases hx
        · exact ⟨id, st, body, rfl, hl, h2 ▸ hx⟩
  · obtain ⟨h1, h2⟩ := keepsIds_step s e (fun id st body he => hresp ⟨id, st, body, he⟩)
    refine ⟨fun x hx hne => ?_, fun x hx hne => ?_⟩
    · rcases h1 with h1 | h1
      · exact absurd (h1 ▸ hx) hne
      · rw [h1] at hx; cases hx
    · rcases h2 with h2 | h2
      · exact absurd (h2 ▸ hx) hne
      · rw [h2] at hx; cases hx

/-! ## The ssh key goes into the box create's JSON as it is -/

/-- A byte that may stand unescaped inside a JSON string and on one line: printable ASCII, not
`"` or `\`. -/
def jsonSafeByte (c : UInt8) : Bool := 32 ≤ c && c < 127 && c ≠ 34 && c ≠ 92

theorem keyTail_bytes : ∀ (n : Nat) (bs : Bytes), keyTail n bs = true →
    ∀ c ∈ bs, isB64Byte c = true ∨ isKeyCommentByte c = true ∨ c = 32
  | 0, [], _ => by simp
  | 0, c :: rest, h => by
    simp only [keyTail, Bool.and_eq_true, decide_eq_true_eq, allBytes_eq_true] at h
    intro x hx
    rcases List.mem_cons.mp hx with rfl | hx
    · exact .inr (.inr h.1.1)
    · exact .inr (.inl (h.2 x hx))
  | _ + 1, [], h => by simp [keyTail] at h
  | n + 1, c :: rest, h => by
    simp only [keyTail, Bool.and_eq_true] at h
    intro x hx
    rcases List.mem_cons.mp hx with rfl | hx
    · exact .inl h.1
    · exact keyTail_bytes n rest h.2 x hx

/-- Every byte of an ssh key the gate accepts (`sshKeyOk`) is printable ASCII and neither `"` nor
`\`: no newline, no quote, nothing that could end the JSON string it is written into or start a
second line or member. -/
theorem ssh_key_json_safe (v : Bytes) (h : sshKeyOk v = true) : ∀ c ∈ v, jsonSafeByte c = true := by
  unfold sshKeyOk at h
  split at h
  · rename_i rest hr
    rw [Bytes.stripPrefix_eq_some] at hr
    subst hr
    intro c hc
    rcases List.mem_append.mp hc with hc | hc
    · have : ∀ x ∈ ed25519Head, jsonSafeByte x = true := by decide
      exact this c hc
    · have hb : ∀ x : UInt8, isB64Byte x = true → jsonSafeByte x = true := by decide
      have hk : ∀ x : UInt8, isKeyCommentByte x = true → jsonSafeByte x = true := by decide
      rcases keyTail_bytes 43 rest h c hc with h1 | h1 | rfl
      · exact hb c h1
      · exact hk c h1
      · decide
  · cases h
