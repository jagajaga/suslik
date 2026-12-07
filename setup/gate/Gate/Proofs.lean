-- SPDX-License-Identifier: AGPL-3.0-only
import Gate.Machine
import Gate.Csp

/-!
# What the gate may send, and where (properties 1–3)

All three are statements about `step`, the gate's only entry point:

1. every request goes to the chosen provider's API or to the new server
   (`step_dest_allowed`), with a `PathOk` path (`step_paths_ok`, so `url_host` gives its URL's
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
  | .provider _ => false
  | .server _ _ _ => true

/-- Property 1: the destinations the gate may contact in state `s`. A server destination is
its address: the name prefix and the wildcard service are free, as the services resolve every
such name to the address in it. -/
def MayContact (s : State) : Dest → Prop
  | .provider p => s.mode = .cloud p
  | .server _ ip _ => ∃ srv, s.server = some srv ∧ srv.ip = some ip

/-- Property 2: where each secret may go, in mode `m`. -/
def SecretKind.AllowedTo (m : Mode) : SecretKind → Dest → Prop
  | .cloudToken,   d => ∃ p, d = .provider p
  | .fetchToken,   d => ∃ p, d = .provider p
  | .signinCode,   d => ∃ pre ip dom, d = .server pre ip dom
  | .anthropicKey, d => (∃ p, d = .provider p) ∨ (m = .linux ∧ ∃ pre ip dom, d = .server pre ip dom)
  | .openaiKey,    d => (∃ p, d = .provider p) ∨ (m = .linux ∧ ∃ pre ip dom, d = .server pre ip dom)
  | .setupCode,    _ => True
  | .feature _,    d => ∃ pre ip dom, d = .server pre ip dom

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

theorem serverRequest_dest (pre ip d id) (c : ServerCall) :
    (serverRequest pre ip d id c).dest = .server pre ip d := by
  cases c <;> rfl

theorem serverRequest_secrets {k : SecretKind} (pre ip d id) (c : ServerCall)
    (h : k ∈ (serverRequest pre ip d id c).secrets) :
    k = .setupCode ∨ k = .signinCode ∨ (∃ f, c = .answers f ∧ k ∈ Part.secretsList f)
      ∨ ∃ f, c = .keys f ∧ k ∈ Part.secretsList f := by
  cases c <;>
    simp_all [serverRequest, Request.secrets, headerSecrets, setupCodeHeader,
      Part.secretsList, Part.secrets]
  all_goals rcases h with h | h <;> simp [h]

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
        k ≠ .signinCode ∧ ∀ x, k ≠ .feature x)
      (hcreate : ∀ a, c = .create a → s.createIssued = false ∧ s'.createIssued = true) :
      Sent s s' (p.request id c)
  | server (pre : Bytes) (ip : IPv4) (d : ServerDomain) (id : UInt32) (c : ServerCall) (srv : ServerRef)
      (hshown : s.serverShown = true) (hsrv : s.server = some srv) (hip : srv.ip = some ip)
      (hsame : s'.server = s.server)
      (hans : ∀ f, c = .answers f →
        s'.mode = .linux ∧ ∀ k ∈ Part.secretsList f, k = .anthropicKey ∨ k = .openaiKey)
      (hkeys : ∀ f, c = .keys f → ∀ k ∈ Part.secretsList f, ∃ x, k = .feature x) :
      Sent s s' (serverRequest pre ip d id c)

def AllSent (s : State) (o : Out) : Prop := ∀ r ∈ o.2.1, Sent s o.1 r

theorem Sent.mono {s t u : State} {r : Request} (h : Sent s t r) (hm : u.mode = t.mode)
    (hc : u.createIssued = t.createIssued) (hs : u.server = t.server) : Sent s u r := by
  cases h with
  | provider p id c hm₀ hm' hok hsec hcreate =>
    exact .provider p id c hm₀ (hm.trans hm') hok hsec
      (fun a ha => ⟨(hcreate a ha).1, hc.trans (hcreate a ha).2⟩)
  | server pre ip d id c srv hshown hsrv hip hsame hans hkeys =>
    exact .server pre ip d id c srv hshown hsrv hip (hs.trans hsame)
      (fun f hf => ⟨hm.trans (hans f hf).1, (hans f hf).2⟩) hkeys

theorem allSent_nil (s t : State) (ns : List Note) : AllSent s (t, [], ns) := by
  intro r hr; cases hr

theorem sendProvider_state (t : State) (p : Provider) (c : Call) :
    (sendProvider t p c).1.mode = t.mode ∧ (sendProvider t p c).1.createIssued = t.createIssued
      ∧ (sendProvider t p c).1.server = t.server := by
  unfold sendProvider; split <;> simp [refuse]

theorem sendProvider_sent (s t : State) (p : Provider) (c : Call)
    (hm : s.mode = .cloud p) (htm : t.mode = s.mode)
    (hsec : ∀ a, c = .create a → ∀ k ∈ Part.secretsList a.userData,
      k ≠ .signinCode ∧ ∀ x, k ≠ .feature x)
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
    (hans : ∀ f, c = .answers f →
      u.mode = .linux ∧ ∀ k ∈ Part.secretsList f, k = .anthropicKey ∨ k = .openaiKey)
    (hkeys : ∀ f, c = .keys f → ∀ k ∈ Part.secretsList f, ∃ x, k = .feature x) :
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
      · exact (h1 r hr).mono hs2.1 hs2.2.1 hs2.2.2
      · exact h2 r hr
    · exact allSent_nil _ _ _
  · exact allSent_nil _ _ _

theorem userData_secrets (s : State) (r : Release) :
    ∀ k ∈ Part.secretsList (userData s r), k ≠ .signinCode ∧ ∀ x, k ≠ .feature x :=
  fun _ hk => ⟨(cloudConfig_secrets _ _ _ _ _ hk).1, cloudConfig_no_feature _ _ _ _ _ hk⟩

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
      ∧ (pollPower t p).1.server = t.server := by
  unfold pollPower
  repeat' split
  all_goals first | exact ⟨rfl, rfl, rfl⟩ | exact sendProvider_state _ _ _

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
  exact sendServer_sent s ip .status _ hip (by rfl) (by intro f h; cases h) (by intro f h; cases h) r hr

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
  · exact (h1 r hr).mono hs2.1 hs2.2.1 hs2.2.2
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
  · rename_i hm
    split
    · exact allSent_nil _ _ _
    · split
      · exact allSent_nil _ _ _
      · split
        · rename_i ip hip
          intro r hr
          exact sendServer_sent s ip _ _ hip (by rfl)
            (fun f hf => by
              cases hf
              exact ⟨hm, fun k hk => linuxAnswers_secrets _ _ hk⟩) (by intro f h; cases h) r hr
        · exact allSent_nil _ _ _
  · exact allSent_nil _ _ _

theorem onSendSigninCode_sent (s : State) : AllSent s (onSendSigninCode s) := by
  unfold onSendSigninCode
  split
  · exact allSent_nil _ _ _
  · split
    · rename_i ip hip
      intro r hr
      exact sendServer_sent s ip .signin _ hip (by rfl) (by intro f h; cases h) (by intro f h; cases h) r hr
    · exact allSent_nil _ _ _

theorem onRetry_sent (s : State) : AllSent s (onRetry s) := by
  unfold onRetry
  split
  · rename_i ip hip
    intro r hr
    exact sendServer_sent s ip .retry _ hip (by rfl) (by intro f h; cases h) (by intro f h; cases h) r hr
  · exact allSent_nil _ _ _

theorem onSendKeys_sent (s : State) : AllSent s (onSendKeys s) := by
  unfold onSendKeys
  split
  · exact allSent_nil _ _ _
  · split
    · exact allSent_nil _ _ _
    · split
      · rename_i ip hip
        intro r hr
        exact sendServer_sent s ip _ _ hip (by rfl) (by intro f h; cases h)
          (fun f hf => by cases hf; exact fun k hk => keysFile_secrets _ hk) r hr
      · exact allSent_nil _ _ _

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
  unfold onResponse onStatusResponse onServerResponse onDeleteResponse ignore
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
    split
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
    | exact onResponseEvent_sent s _ _ _
    | exact onNetErrorEvent_sent s _
    | skip
  all_goals
    simp only [step, onChooseCloud, onChooseLinux, onSecretSet, onSetAnswer, onSetRelease,
      onSetLinuxServer, onServerShown, onRenderCloudInit, ignore, refuse]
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
  | server pre ip d id c srv _ hsrv hip hsame =>
    rw [serverRequest_dest]; exact ⟨srv, hsame.trans hsrv, hip⟩

theorem step_paths_ok (h : step s e = (s', rs, ns)) : ∀ r ∈ rs, PathOk r.path := by
  intro r hr
  cases sent_of_step h r hr with
  | provider p id c _ _ hok => exact request_path p id c hok
  | server pre ip d id c => exact serverRequest_path pre ip d id c

theorem gate_dest_in_csp (d : Dest) : cspAllows connectSrc b!"https" d.host = true := by
  rw [csp_iff_allowlist]
  cases d with
  | provider p =>
    cases p
    · exact ⟨⟨providerHost .hetzner, false⟩, by simp [allowlist], by rfl⟩
    · exact ⟨⟨providerHost .digitalocean, false⟩, by simp [allowlist], by rfl⟩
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

theorem allowed_provider (m : Mode) (k : SecretKind) (p : Provider)
    (hk : k ≠ .signinCode ∧ ∀ x, k ≠ .feature x) : k.AllowedTo m (.provider p) := by
  cases k <;> simp_all [SecretKind.AllowedTo]

theorem step_secrets_placed (h : step s e = (s', rs, ns)) :
    ∀ r ∈ rs, ∀ k ∈ r.secrets, k.AllowedTo s'.mode r.dest := by
  intro r hr k hk
  cases sent_of_step h r hr with
  | provider p id c _ _ _ hsec =>
    rw [request_dest]
    apply allowed_provider
    rcases request_secrets p id c hk with rfl | ⟨a, rfl, ha⟩
    · exact ⟨by decide, fun x => by simp⟩
    · exact hsec a rfl k ha
  | server pre ip d id c srv _ _ _ _ hans hkeys =>
    rw [serverRequest_dest]
    rcases serverRequest_secrets pre ip d id c hk with rfl | rfl | ⟨f, rfl, hf⟩ | ⟨f, rfl, hf⟩
    · trivial
    · exact ⟨pre, ip, d, rfl⟩
    · obtain ⟨hl, hks⟩ := hans f rfl
      rcases hks k hf with rfl | rfl
      · exact .inr ⟨hl, pre, ip, d, rfl⟩
      · exact .inr ⟨hl, pre, ip, d, rfl⟩
    · obtain ⟨x, rfl⟩ := hkeys f rfl k hf
      exact ⟨pre, ip, d, rfl⟩

/-! ## Property 3 -/

theorem server_shown_before_request (h : step s e = (s', rs, ns)) :
    ∀ r ∈ rs, r.dest.isServer → s.serverShown = true ∧ s'.server = s.server := by
  intro r hr hd
  cases sent_of_step h r hr with
  | provider p id c => rw [request_dest] at hd; cases hd
  | server pre ip d id c srv hshown _ _ hsame => exact ⟨hshown, hsame⟩

theorem at_most_one_create (hc : s.createIssued = true) :
    ∀ r ∈ (step s e).2.1, r.method ≠ .post ∨ r.dest.isServer := by
  intro r hr
  cases step_sent s e r hr with
  | provider p id c _ _ _ _ hcreate =>
    refine .inl fun hp => ?_
    obtain ⟨a, rfl⟩ := request_post p id _ hp
    rw [(hcreate a rfl).1] at hc
    cases hc
  | server pre ip d id c => rw [serverRequest_dest]; exact .inr rfl

theorem create_sets_flag (h : step s e = (s', rs, ns)) (r : Request) (hr : r ∈ rs)
    (hp : r.method = .post) (hd : ¬ r.dest.isServer) : s'.createIssued = true := by
  cases sent_of_step h r hr with
  | provider p id c _ _ _ _ hcreate =>
    obtain ⟨a, rfl⟩ := request_post p id _ hp
    exact (hcreate a rfl).2
  | server pre ip d id c => rw [serverRequest_dest] at hd; exact absurd rfl hd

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
      exact ⟨h2.1.trans h1.1, h2.2.2.trans h1.2.2⟩
    · have h1 := pollStatus_state s ip
      exact ⟨h1.1, h1.2.2⟩
  · split
    · unfold pollProvider
      repeat' split
      all_goals first
        | exact ⟨rfl, rfl⟩
        | exact ⟨(sendProvider_state _ _ _).1, (sendProvider_state _ _ _).2.2⟩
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
      simp only [Keeps, sendProvider]
      (repeat' split) <;> simp_all [refuse]
    · simp [Keeps, ignore]
  case tick => exact onTick_keeps s
  -- The others, each by its function's cases.
  all_goals
    unfold step onSecretSet onSetAnswer onSetRelease onCheckToken onLoadCatalog onCreate
      onDelete onResume onSendLinuxAnswers onServerShown onSendSigninCode
      onRetry onRenderCloudInit onSendKeys
    simp only [Keeps, sendProvider, sendServer, ignore, refuse]
    (repeat' split) <;> simp_all

theorem onResponse_mode (s : State) (op : Op) (d : Option ServerDomain) (st : UInt16) (body : Bytes) :
    (onResponse s op d st body).1.mode = s.mode := by
  unfold onResponse onStatusResponse onServerResponse onDeleteResponse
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
    simp only [onResponse, onStatusResponse, onServerResponse, onDeleteResponse, setServer, ignore] <;>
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
