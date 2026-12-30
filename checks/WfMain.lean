/- Read one declaration name per line from WF_FACT_TARGETS and write JSON lines to WF_OUT.
   Each record includes the elaborated type, binder visibility and use, and axioms. -/
open Lean Meta Elab

namespace WorkflowChecks

def wfPP (e : Expr) : MetaM String := return (← ppExpr e).pretty

def signature? (n : Name) : MetaM (Option String) := do
  try
    return some ((← PrettyPrinter.ppSignature n).fmt.pretty 84)
  catch _ => return none

/-- Offsets count non-whitespace characters, so wrapping a printed type preserves its links. -/
private structure Quantified where
  offset : Nat := 0
  keys : Std.HashMap FVarId Nat := {}
  rows : Array Json := #[]
  uses : Array (Array Nat) := #[]

private partial def visitQuantifiers (p : FormatWithInfos) (parent : Option TermInfo)
    (tt : Widget.TaggedText (Nat × Nat)) : StateRefT Quantified MetaM Unit := do
  match tt with
  | .text s =>
    modify fun st => { st with offset := st.offset + (s.toList.filter (!·.isWhitespace)).length }
  | .append ts => ts.forM (visitQuantifiers p parent)
  | .tag (pos, _) body =>
    let some (.ofTermInfo ti) := p.infos.get? pos | visitQuantifiers p parent body
    if let .fvar id := ti.expr then
      let st ← get
      if let some i := st.keys[id]? then
        modify fun s => { s with uses := s.uses.modify i (·.push st.offset) }
      else if let some outer := parent then
        -- The identifier introducing a variable is inside its quantifier's tag,
        -- but the variable does not yet exist in the quantifier's local context.
        let existsQ := outer.expr.isAppOf ``Exists
        if !outer.lctx.contains id && (existsQ || outer.expr.isForall) then
          let name := body.stripTags.trimAscii.toString
          let some decl := ti.lctx.find? id | visitQuantifiers p (some ti) body
          let type ← withLCtx' ti.lctx <| wfPP decl.type
          let visible := ti.lctx.getFVarIds.filterMap (fun x => st.keys[x]?.map (· + 1))
          let row := Json.mkObj [("name", toJson name), ("type", toJson type),
            ("quantifier", toJson (if existsQ then "∃" else "∀")), ("scope", toJson visible)]
          set { st with
            keys := st.keys.insert id st.rows.size
            rows := st.rows.push row
            uses := st.uses.push #[st.offset] }
    visitQuantifiers p (some ti) body

private def conclusionInfo (e : Expr) : MetaM (String × Array Json) := do
  let p ← PrettyPrinter.ppExprWithInfos e
  let text := Widget.TaggedText.prettyTagged p.fmt
  let (_, st) ← (visitQuantifiers p none text).run {}
  return (text.stripTags, st.rows.mapIdx fun i row =>
    row.setObjVal! "offsets" (toJson st.uses[i]!))

def checkNegation (n : Name) (ty : Expr) : M Json := do
  let neg := (n.toString ++ "_counterexample").toName
  let some (.thmInfo th) := (← getEnv).find? neg | return Json.null
  unless ← isOurs neg do return Json.null
  -- Only the witness's universe parameters are flexible. The target stays fixed.
  let candidate ← inferType (← mkConstWithFreshMVarLevels neg)
  unless ← isDefEq candidate (mkApp (mkConst ``Not) ty) do return Json.null
  if (← instantiateMVars candidate).hasLevelMVar then return Json.null
  let used ← collectAxioms neg
  let rng ← findDeclarationRanges? neg
  let doc ← try findDocString? (← getEnv) neg catch _ => pure none
  return Json.mkObj [("name", toJson neg.toString),
    ("module", toJson (← modOf neg).toString),
    ("line", toJson (rng.map (·.range.pos.line) |>.getD 0)),
    ("end_line", toJson (rng.map (·.range.endPos.line) |>.getD 0)),
    ("type", toJson (← wfPP th.type)), ("doc", toJson doc),
    ("axioms", toJson (used.map fun a => a.toString))]

def wfOne (n : Name) : M Json := do
  let env ← getEnv
  let some ci := env.find? n |
    return Json.mkObj [("name", toJson n.toString), ("missing", true)]
  let axs ← collectAxioms n
  let rng ← findDeclarationRanges? n
  let ty := ci.type
  let counterexample ← checkNegation n ty
  let deps := stmtDeps ty
  let nb := nForall ty
  let body? := (ci.value? (allowOpaque := true)).map (binderBody · nb)
  let full ← withOptions (fun o => (o.setBool `pp.all true).setBool `pp.deepTerms true) (wfPP ty)
  let (binders, (concl, quantified)) ← forallBoundedTelescope ty nb fun xs c => do
    let mut bs : Array Json := #[]
    for i in [:xs.size] do
      let d ← xs[i]!.fvarId!.getDecl
      let isP ← try isProp d.type catch _ => pure false
      let k := nb - 1 - i
      let direct := body?.all (·.hasLooseBVar k)
      let eff ← match body? with
        | some body => occ body k
        | none => pure true
      bs := bs.push (Json.mkObj [
        ("name", toJson d.userName.toString), ("visibility", toJson (visibility d.binderInfo)),
        ("is_prop", toJson isP), ("type", toJson (← wfPP d.type)),
        ("statement_depends", toJson (deps.getD i true)),
        ("used_in_proof", toJson direct), ("effectively_used", toJson eff)])
    return (bs, ← conclusionInfo c)
  return Json.mkObj [
    ("name", toJson n.toString), ("kind", toJson (kindOf ci)), ("module", toJson (← modOf n).toString),
    ("line", toJson (rng.map (·.range.pos.line) |>.getD 0)),
    ("signature", toJson (← signature? n)),
    ("type", toJson (← wfPP ty)), ("full_type", toJson full), ("type_key", Identity.typeKey ci),
    ("conclusion", toJson concl), ("variables", Json.arr quantified),
    ("binders", Json.arr binders), ("axioms", Json.arr (axs.map (fun a => toJson a.toString))),
    ("counterexample", counterexample),
    ("type_constants", Json.arr (ty.getUsedConstants.map fun c => toJson c.toString)),
    ("value_pp", toJson (← match ci with
        | .defnInfo dv => (do pure (← wfPP dv.value))
        | _ => pure ""))]

def wfMain : M Unit := do
  let some tpath ← IO.getEnv "WF_FACT_TARGETS" | throwError "WF_FACT_TARGETS unset"
  let some out ← IO.getEnv "WF_OUT" | throwError "WF_OUT unset"
  let lines ← IO.FS.lines tpath
  let h ← IO.FS.Handle.mk out .write
  for l in lines do
    if l.trimAscii.toString.isEmpty then continue
    let n := l.trimAscii.toString.toName
    let j ← try wfOne n
      catch e => pure (Json.mkObj [("name", toJson n.toString), ("error", toJson (← e.toMessageData.toString))])
    h.putStrLn j.compress
    h.flush

end WorkflowChecks

set_option maxHeartbeats 0 in
#eval show MetaM Unit from do
  let st ← WorkflowChecks.initSt
  let ((), _) ← WorkflowChecks.wfMain.run st
  pure ()
