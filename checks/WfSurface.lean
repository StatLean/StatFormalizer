/- Trace target statements through project definitions, structures and instances.
   Skip theorem proofs so proof edits leave the statement keys stable.
   Read roots from WF_TARGETS and write the result when WF_SURFACE_OUT is set. -/
open Lean Meta Elab

namespace WorkflowChecks

/-- Constants a declaration's meaning depends on: its type, and its value unless it is a theorem. -/
def meaningDeps (ci : ConstantInfo) : Array Name :=
  match ci with
  | .defnInfo d => d.type.getUsedConstants ++ d.value.getUsedConstants
  | .opaqueInfo d => d.type.getUsedConstants ++ d.value.getUsedConstants
  | .thmInfo d => d.type.getUsedConstants
  | .inductInfo d => d.type.getUsedConstants ++ d.all.toArray ++ d.ctors.toArray
  | .ctorInfo d => d.type.getUsedConstants.push d.induct
  | .recInfo d => d.rules.foldl (fun deps r => deps ++ r.rhs.getUsedConstants)
                    (d.type.getUsedConstants ++ d.all.toArray)
  | ci => ci.type.getUsedConstants

/-- Proof references are checked separately from the statement fingerprint. -/
def proofDeps (ci : ConstantInfo) : Array Name :=
  match ci with
  | .thmInfo th => th.type.getUsedConstants ++ th.value.getUsedConstants
  | _ => meaningDeps ci

/-- Theorems other than the roots are skipped: by proof irrelevance a proof term inside a definition or a
statement does not change its meaning, so the lemmas such terms mention are not part of the surface. -/
partial def surfaceWalk (roots : List Name) (todo : List Name) (seen : Std.HashSet Name) (acc : Array Name) :
    M (Array Name) := do
  match todo with
  | [] => return acc
  | n :: rest =>
    if seen.contains n then
      surfaceWalk roots rest seen acc
    else
      let seen := seen.insert n
      match (← getEnv).find? n with
      | none => surfaceWalk roots rest seen acc
      | some ci =>
        if ci matches .thmInfo _ && !roots.contains n then
          surfaceWalk roots rest seen acc
        else
          let ours ← (meaningDeps ci).filterM isOurs
          surfaceWalk roots (rest ++ ours.toList) seen (acc.push n)

def valueKey (ci : ConstantInfo) : Json :=
  open Identity in
  match ci with
  | .defnInfo d => expression d.value
  | .opaqueInfo d => expression d.value
  | .inductInfo d => .arr #[toJson d.numParams, toJson d.numIndices, toJson (d.all.map nameKey),
      toJson (d.ctors.map nameKey), toJson d.numNested, toJson d.isRec, toJson d.isReflexive]
  | .ctorInfo d => .arr #[nameKey d.induct, toJson d.cidx, toJson d.numParams, toJson d.numFields]
  | .recInfo d => .arr #[toJson (d.all.map nameKey), toJson d.numParams, toJson d.numIndices,
      toJson d.numMotives, toJson d.numMinors, toJson d.k, toJson (d.rules.map fun r =>
        Json.arr #[nameKey r.ctor, toJson r.nfields, expression r.rhs])]
  | _ => .null

def directSorry (ci : ConstantInfo) : Bool :=
  ci.type.hasSorry || (ci.value? (allowOpaque := true)).any Expr.hasSorry

def surfaceEntry (n : Name) : M Json := do
  let env ← getEnv
  let some ci := env.find? n | return Json.mkObj [("name", toJson n.toString), ("missing", true)]
  let rng ← findDeclarationRanges? n
  let inst ← isInstance n
  -- Private names contain an internal prefix even on declarations with a source location.
  let internal := (n.isInternal && rng.isNone) || isAuxRecursor env n || (← isMatcher n)
  return Json.mkObj [
    ("name", toJson n.toString), ("kind", toJson (kindOf ci)), ("module", toJson (← modOf n).toString),
    ("display_name", toJson (privateToUserName n).toString),
    ("line", toJson (rng.map (·.range.pos.line) |>.getD 0)),
    ("end_line", toJson (rng.map (·.range.endPos.line) |>.getD 0)),
    ("internal", toJson internal), ("instance", toJson inst),
    ("lean_signature", toJson (← signature? n)),
    ("type", toJson (← wfPP ci.type)), ("type_key", Identity.typeKey ci),
    ("value_key", valueKey ci),
    ("uses_sorry", toJson (if ci.isTheorem then ci.type.hasSorry else directSorry ci)),
    ("value_pp", toJson (← match ci with
        | .defnInfo d => (do pure (trunc (← wfPP d.value) 4000))
        | _ => pure ""))]

def surfaceMain : M Unit := do
  let some out ← IO.getEnv "WF_SURFACE_OUT" | return
  let some tpath ← IO.getEnv "WF_TARGETS" | throwError "WF_TARGETS unset"
  let roots := ((← IO.FS.lines tpath).toList.map (·.trimAscii.toString)).filter (· ≠ "") |>.map String.toName
  let env ← getEnv
  let names ← surfaceWalk roots roots {} #[]
  let mut entries : Array Json := #[]
  let mut external : Std.HashSet Name := {}
  for n in names do
    let mut deps := #[]
    if let some ci := env.find? n then
      for c in meaningDeps ci do
        if ← isOurs c then deps := deps.push c.toString
        else if !c.isInternal then external := external.insert c
    entries := entries.push ((← surfaceEntry n).setObjVal! "dependencies" (toJson deps))
  let st ← get
  let ourAxioms := env.constants.fold (init := #[]) fun acc n ci =>
    match ci with
    | .axiomInfo _ => if isOursIn st.ours env n then acc.push n.toString else acc
    | _ => acc
  let ext := external.toArray.map (·.toString) |>.qsort (· < ·)
  let modules := st.ours.toArray.map (fun i => st.mods[i]!.toString) |>.qsort (· < ·)
  let localDecls := env.constants.fold (init := #[]) fun acc n ci =>
    if !isOursIn st.ours env n then acc else
    match env.getModuleIdxFor? n with
    | some i => acc.push (n, ci, st.mods[i.toNat]!)
    | none => acc
  let checkProofs := localDecls.any fun (n, _, _) => n.toString.endsWith "_counterexample"
  let mut ourDecls := #[]
  for (n, ci, mod) in localDecls do
    let neg ← if checkProofs && ci.isTheorem then checkNegation n ci.type else pure Json.null
    let refs := if checkProofs then (proofDeps ci).filter (isOursIn st.ours env) else #[]
    ourDecls := ourDecls.push (Json.mkObj [
      ("name", toJson n.toString), ("module", toJson mod.toString),
      ("kind", toJson (kindOf ci)), ("sorry", toJson (directSorry ci)),
      ("counterexample", neg), ("refs", toJson (refs.map Name.toString))])
  let j := Json.mkObj [("roots", toJson (roots.map (·.toString))), ("entries", Json.arr entries),
                       ("external", toJson ext), ("our_axioms", toJson ourAxioms),
                       ("modules", toJson modules), ("decls", Json.arr ourDecls)]
  IO.FS.writeFile out j.compress

end WorkflowChecks

set_option maxHeartbeats 0 in
#eval show MetaM Unit from do
  let st ← WorkflowChecks.initSt
  let ((), _) ← WorkflowChecks.surfaceMain.run st
  pure ()
