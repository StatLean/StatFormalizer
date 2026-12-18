/- Shared utilities for inspecting declarations in the imported project.
   Effective binder use ignores arguments passed to unused local parameters.
   The host prepends the imports and appends the inspection drivers. -/
open Lean Meta Elab

namespace WorkflowChecks

structure St where
  inert : Std.HashMap Name (Array Bool) := {}
  busy : Std.HashSet Name := {}
  occ : Std.HashMap (Expr × Nat) Bool := {}
  /-- module names, computed once (`EnvironmentHeader.moduleNames` rebuilds the array per call) -/
  mods : Array Name := #[]
  /-- indices of our modules -/
  ours : Std.HashSet Nat := {}

abbrev M := StateRefT St MetaM

/-- Module prefixes whose declarations are analyzed for inert parameters. -/
def ourPrefixes : Array Name := #[`Formal]

def modOfIn (mods : Array Name) (env : Environment) (n : Name) : Name :=
  match env.getModuleIdxFor? n with
  | some i => mods[i.toNat]!
  | none => env.mainModule

def isOursIn (ours : Std.HashSet Nat) (env : Environment) (n : Name) : Bool :=
  match env.getModuleIdxFor? n with
  | none => true  -- declared in the file being elaborated
  | some i => ours.contains i.toNat

def initSt : MetaM St := do
  let env ← getEnv
  let mods := env.header.moduleNames
  -- WF_MODULE_PREFIXES accepts comma-separated module prefixes and defaults to `Formal`.
  let pres : Array Name := match (← IO.getEnv "WF_MODULE_PREFIXES") with
    | some s => ((s.splitOn ",").filter (· ≠ "")).toArray.map String.toName
    | none => ourPrefixes
  let mut ours : Std.HashSet Nat := {}
  for i in [:mods.size] do
    if pres.any (·.isPrefixOf mods[i]!) then ours := ours.insert i
  return { mods, ours }

def modOf (n : Name) : M Name := do return modOfIn (← get).mods (← getEnv) n
def isOurs (n : Name) : M Bool := do return isOursIn (← get).ours (← getEnv) n

partial def nForall : Expr → Nat
  | .forallE _ _ b _ => nForall b + 1
  | .mdata _ b => nForall b
  | _ => 0

/-- Expose the body under all statement binders, eta-expanding aliases and partial applications. -/
partial def binderBody (e : Expr) (n : Nat) : Expr :=
  if n == 0 then e else
  match e.consumeMData with
  | .lam _ _ b _ => binderBody b (n - 1)
  | .letE _ _ v b _ => binderBody (b.instantiate1 v) n
  | fn => mkAppN (fn.liftLooseBVars 0 n) ((Array.range n).map fun i => .bvar (n - 1 - i))

/-- For each leading binder of `ty`: does it occur in the later binder types or the conclusion? -/
partial def stmtDeps (ty : Expr) (acc : Array Bool := #[]) : Array Bool :=
  match ty with
  | .forallE _ _ b _ => stmtDeps b (acc.push (b.hasLooseBVar 0))
  | .mdata _ b => stmtDeps b acc
  | _ => acc

mutual
/-- Effective occurrence of loose bound variable `k` in `e`. -/
partial def occ (e : Expr) (k : Nat) : M Bool := do
  if e.looseBVarRange ≤ k then return false
  if let some r := (← get).occ[(e, k)]? then return r
  let r ← occCore e k
  modify fun s => { s with occ := s.occ.insert (e, k) r }
  return r

partial def occArgs (args : Array Expr) (k : Nat) (skip : Nat → Bool) : M Bool := do
  for i in [:args.size] do
    if skip i then continue
    if ← occ args[i]! k then return true
  return false

partial def occCore (e : Expr) (k : Nat) : M Bool := do
  match e with
  | .bvar i => return i == k
  | .app .. =>
    let fn := e.getAppFn
    let args := e.getAppArgs
    match fn with
    | .const c _ =>
      if c == `letFun && args.size ≥ 4 then
        -- `letFun v f`: the value only counts if `f` uses its bound variable
        let f := args[3]!
        let fUses ← match f with
          | .lam _ _ b _ => occ b 0
          | _ => pure true
        occArgs args k (fun i => i == 2 && !fUses)
      else
        let inert ← inertOf c
        occArgs args k (fun i => inert.getD i false)
    | .lam _ t _ _ =>
      if ← occ t k then return true
      occ e.headBeta k
    | _ =>
      if ← occ fn k then return true
      occArgs args k (fun _ => false)
  | .lam _ t b _ => return (← occ t k) || (← occ b (k + 1))
  | .forallE _ t b _ => return (← occ t k) || (← occ b (k + 1))
  | .letE _ t v b _ =>
    if ← occ t k then return true
    -- Expose the callee of `let f := aux; f h` before examining its arguments.
    if t.isForall then return ← occ (b.instantiate1 v) k
    if ← occ b (k + 1) then return true
    if ← occ b 0 then occ v k else return false
  | .mdata _ b => occ b k
  | .proj _ _ b => occ b k
  | _ => return false

/-- A local parameter is inert when neither the body nor the statement depends on it.
Keep all arguments of external declarations and declarations without a body. -/
partial def inertOf (c : Name) : M (Array Bool) := do
  if let some r := (← get).inert[c]? then return r
  if (← get).busy.contains c then return #[]
  unless ← isOurs c do
    modify fun s => { s with inert := s.inert.insert c #[] }
    return #[]
  let some ci := (← getEnv).find? c | return #[]
  let some value := ci.value? (allowOpaque := true) | return #[]
  modify fun s => { s with busy := s.busy.insert c }
  let n := nForall ci.type
  let deps := stmtDeps ci.type
  let body := binderBody value n
  let mut r : Array Bool := #[]
  for i in [:n] do
    let used ← occ body (n - 1 - i)
    r := r.push (!used && !deps.getD i true)
  modify fun s => { s with inert := s.inert.insert c r, busy := s.busy.erase c }
  return r
end

def kindOf : ConstantInfo → String
  | .thmInfo _ => "theorem" | .defnInfo _ => "def" | .axiomInfo _ => "axiom"
  | .opaqueInfo _ => "opaque" | .inductInfo _ => "inductive" | .ctorInfo _ => "ctor"
  | .recInfo _ => "rec" | .quotInfo _ => "quot"

def visibility : BinderInfo → String
  | .default => "explicit" | .implicit => "implicit"
  | .strictImplicit => "strict_implicit" | .instImplicit => "instance_implicit"

namespace Identity

/-- Preserve the distinction between numeric and string components of a kernel name. -/
def nameKey (n : Name) : Json :=
  toJson <| n.components.map fun
    | .str _ s => Json.str s
    | .num _ i => Json.arr #[toJson (toString i)]
    | .anonymous => Json.null

/- Emit a postorder DAG. The first two caches avoid revisiting shared subterms.
   Intern the encoded nodes too, so differences in metadata or sharing cannot
   affect the numbering. Only the full nodes and their indices leave Lean. -/
private structure Graph where
  exprs : ExprStructMap Json := {}
  levels : Std.HashMap Level Json := {}
  indices : Std.HashMap Json Json := {}
  nodes : Array Json := #[]

private def intern (node : Json) : StateM Graph Json := do
  if let some i := (← get).indices[node]? then return i
  let i := toJson (← get).nodes.size
  modify fun g => { g with indices := g.indices.insert node i, nodes := g.nodes.push node }
  return i

private partial def level (u : Level) : StateM Graph Json := do
  if let some i := (← get).levels[u]? then return i
  let node ← match u with
    | .zero => pure <| Json.arr #["zero"]
    | .succ a => pure <| Json.arr #["succ", ← level a]
    | .max a b => pure <| Json.arr #["max", ← level a, ← level b]
    | .imax a b => pure <| Json.arr #["imax", ← level a, ← level b]
    | .param n => pure <| Json.arr #["param", nameKey n]
    | .mvar id => pure <| Json.arr #["levelMVar", nameKey id.name]
  let i ← intern node
  modify fun g => { g with levels := g.levels.insert u i }
  return i

private partial def expr (e : Expr) : StateM Graph Json := do
  if let some i := (← get).exprs[ExprStructEq.mk e]? then return i
  let node ← match e with
    | .mdata _ a => return ← expr a
    | .bvar i => pure <| Json.arr #["bvar", toJson i]
    | .fvar id => pure <| Json.arr #["fvar", nameKey id.name]
    | .mvar id => pure <| Json.arr #["mvar", nameKey id.name]
    | .sort u => pure <| Json.arr #["sort", ← level u]
    | .const n us => pure <| Json.arr #["const", nameKey n, toJson (← us.mapM level)]
    | .app f a => pure <| Json.arr #["app", ← expr f, ← expr a]
    | .lam n t b bi => pure <| Json.arr #["lam", nameKey n, ← expr t, ← expr b, visibility bi]
    | .forallE n t b bi => pure <| Json.arr #["forall", nameKey n, ← expr t, ← expr b, visibility bi]
    | .letE n t v b nd => pure <| Json.arr #["let", nameKey n, ← expr t, ← expr v, ← expr b, toJson nd]
    | .lit (.natVal i) => pure <| Json.arr #["nat", toJson (toString i)]
    | .lit (.strVal s) => pure <| Json.arr #["str", s]
    | .proj n i a => pure <| Json.arr #["proj", nameKey n, toJson i, ← expr a]
  let i ← intern node
  modify fun g => { g with exprs := g.exprs.insert ⟨e⟩ i }
  return i

def expression (e : Expr) : Json :=
  let (root, g) := (expr e).run {}
  .arr #[root, .arr g.nodes]

def typeKey (ci : ConstantInfo) : Json :=
  .arr #[nameKey ci.name, kindOf ci, toJson ci.isUnsafe, toJson ci.isPartial,
         toJson (ci.levelParams.map nameKey), expression ci.type]

end Identity

def trunc (s : String) (n : Nat := 400) : String :=
  if s.length ≤ n then s else String.ofList (s.toList.take n) ++ "…"

end WorkflowChecks
