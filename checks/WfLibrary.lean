/- Collect documentation for the reader after the final check. Follow project
   helpers, stopping at the first declaration from an imported library. -/
open Lean Meta

namespace WorkflowChecks

def libraryUses (root : Name) : M (Array Name) := do
  let env ← getEnv
  let mut pending := [root]
  let mut seen : Std.HashSet Name := {}
  let mut uses := #[]
  while !pending.isEmpty do
    let n :: rest := pending | break
    pending := rest
    if seen.contains n then continue
    seen := seen.insert n
    let some ci := env.find? n | continue
    if ← isOurs n then
      let deps := match ci with
        | .thmInfo th => th.type.getUsedConstants ++ th.value.getUsedConstants
        | _ => meaningDeps ci
      pending := deps.toList ++ pending
    else
      if n.isInternal || isPrivateName n then continue
      let mod ← modOf n
      unless (`Mathlib).isPrefixOf mod || (`StatLean).isPrefixOf mod do continue
      if (ci matches .ctorInfo _) || (ci matches .recInfo _) then continue
      if ← isInstance n then continue
      uses := uses.push n
  return uses

def libraryEntry (n : Name) : M Json := do
  let env ← getEnv
  let ci ← getConstInfo n
  let rng ← findDeclarationRanges? n
  let doc ← try findDocString? env n catch _ => pure none
  let sig ← if ci matches .thmInfo _ then signature? n else pure none
  return Json.mkObj [
    ("name", toJson n.toString), ("module", toJson (← modOf n).toString),
    ("line", toJson (rng.map (·.range.pos.line))), ("column", toJson (rng.map (·.range.pos.column))),
    ("end_column", toJson (rng.map (·.range.endPos.column))),
    ("end_line", toJson (rng.map (·.range.endPos.line))),
    ("kind", toJson (kindOf ci)), ("doc", toJson doc),
    ("signature", toJson sig), ("type", toJson (← wfPP ci.type))]

def writeLibrary : M Unit := do
  let some path ← IO.getEnv "WF_TARGETS" | return
  let some dest ← IO.getEnv "WF_LIBRARY" | return
  let roots := ((← IO.FS.lines path).toList.map (·.trimAscii.toString)).filter (· ≠ "") |>.map String.toName
  let names ← surfaceWalk roots roots {} #[]
  let mut seen : Std.HashSet Name := {}
  let mut entries := #[]
  let mut links := []
  for n in names do
    let uses ← libraryUses n
    links := (n.toString, toJson (uses.map Name.toString)) :: links
    for dep in uses do
      if seen.contains dep then continue
      seen := seen.insert dep
      try
        entries := entries.push (← libraryEntry dep)
      catch _ => continue
  IO.FS.writeFile dest (Json.mkObj [("links", Json.mkObj links), ("entries", Json.arr entries)]).compress

end WorkflowChecks

set_option maxHeartbeats 0 in
#eval show MetaM Unit from do
  let st ← WorkflowChecks.initSt
  let ((), _) ← WorkflowChecks.writeLibrary.run st
  pure ()
